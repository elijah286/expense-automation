"""
Store secrets in the system keychain (macOS Keychain / Windows Credential Manager).

Oracle sign-in uses a separate, portal-bound entry. Legacy v1 blobs that included
an expense password are migrated to API keys only on load.
"""

from __future__ import annotations

import json
import threading
from urllib.parse import urlsplit
from typing import Any

KEYRING_SERVICE = "expense-automator"
KEYRING_CREDENTIALS_V1 = "credentials_v1"
LEGACY_OPENAI = "openai_api_key"
LEGACY_EXPENSE = "expense_portal_password"
ORACLE_CREDENTIALS = "oracle_credentials_v1"

_rlock = threading.RLock()
_blob: dict[str, str] | None = None
_loaded = False
_oracle_blob: dict[str, str] | str | None = None  # A cached read error is reported without prompting again.

# When True, skip keyring access until the user continues in the secure storage notice.
_keychain_gated = False


def _coerce_blob(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    return {
        "openai_api_key": str(raw.get("openai_api_key") or "").strip(),
        "gemini_api_key": str(raw.get("gemini_api_key") or "").strip(),
        "claude_api_key": str(raw.get("claude_api_key") or "").strip(),
    }


def _persist_v1(blob: dict[str, str]) -> None:
    import keyring

    keyring.set_password(KEYRING_SERVICE, KEYRING_CREDENTIALS_V1, json.dumps(blob, ensure_ascii=False))


def _delete_legacy() -> None:
    import keyring

    for account in (LEGACY_OPENAI, LEGACY_EXPENSE):
        try:
            keyring.delete_password(KEYRING_SERVICE, account)
        except Exception:
            pass


def enable_keychain_access_gate() -> None:
    """Web UI: defer keyring reads/writes until the user accepts the security notice."""
    global _keychain_gated
    _keychain_gated = True


def is_keychain_access_gated() -> bool:
    return _keychain_gated


def grant_keychain_access_after_user_consent(*, preload_oracle: bool = False) -> str | None:
    """Load secrets after the in-app notice, before allowing other reads."""
    global _keychain_gated, _loaded, _blob, _oracle_blob
    with _rlock:
        _keychain_gated = True
        _loaded = False
        _blob = None
        _oracle_blob = None
        _load_blob(after_consent=True, report_access_failure=preload_oracle)
        if preload_oracle:
            try:
                _oracle_blob = _read_oracle_credentials()
            except RuntimeError as exc:
                _oracle_blob = str(exc)
        _keychain_gated = False
        return _oracle_blob if isinstance(_oracle_blob, str) else None


def _read_ai_keyring_entry(account: str, *, report_access_failure: bool) -> str | None:
    import keyring
    from keyring.errors import KeyringError

    try:
        return keyring.get_password(KEYRING_SERVICE, account)
    except (KeyringError, OSError, RuntimeError):
        if report_access_failure:
            raise RuntimeError("Could not unlock saved credentials in Keychain.") from None
        return None


def _load_blob(*, after_consent: bool = False, report_access_failure: bool = False) -> dict[str, str]:
    """Populate _blob from Keychain (prefer single v1 entry).

    Each macOS Security.framework / ``security`` invocation can produce its own prompt.
    We call ``get_password`` for ``credentials_v1`` at most once per load. The legacy
    ``openai_api_key`` item is read only when v1 did not yield a usable blob (missing,
    corrupt, or wrong shape), so a normal v1-only install does not touch the legacy item.
    In-process caching (_loaded) ensures we do not re-query the keychain on every
    ``get_keychain_openai_key`` call.
    """
    global _blob, _loaded
    if _keychain_gated and not after_consent:
        return {"openai_api_key": ""}
    with _rlock:
        if _keychain_gated and not after_consent:
            return {"openai_api_key": ""}

        if _loaded and _blob is not None:
            return _blob.copy()

        import keyring

        v1_raw = _read_ai_keyring_entry(KEYRING_CREDENTIALS_V1, report_access_failure=report_access_failure)

        v1_needs_clean_persist = False
        v1_usable = False
        if v1_raw:
            try:
                data = json.loads(v1_raw)
                if isinstance(data, dict) and data.get("expense_portal_password"):
                    v1_needs_clean_persist = True
                got = _coerce_blob(data)
                if got is not None:
                    v1_usable = True
                    _blob = got
                    _loaded = True
                    if v1_needs_clean_persist:
                        try:
                            _persist_v1(_blob)
                        except Exception:
                            pass
                    return _blob.copy()
            except Exception:
                pass

        oa = ""
        if not v1_usable:
            oa = (_read_ai_keyring_entry(LEGACY_OPENAI, report_access_failure=report_access_failure) or "").strip()

        merged = {"openai_api_key": oa}
        _blob = merged
        _loaded = True

        if oa:
            try:
                _persist_v1(merged)
                _delete_legacy()
            except Exception:
                pass
        try:
            keyring.delete_password(KEYRING_SERVICE, LEGACY_EXPENSE)
        except Exception:
            pass

        return merged.copy()


def warm_up() -> None:
    """Populate the AI credential cache when secure storage is accessible."""
    _load_blob()


def get_keychain_openai_key() -> str:
    return _load_blob().get("openai_api_key", "")


def get_keychain_expense_password() -> str:
    return get_oracle_credentials().get("password", "")


def set_keychain_openai_key(key: str) -> str | None:
    return _update_ai_keys(openai_api_key=key.strip())


def _update_ai_keys(**keys: str) -> str | None:
    global _blob, _loaded
    with _rlock:
        if _keychain_gated:
            return (
                'Open the "Secure storage" notice and choose Continue to save your API key in the system keychain.'
                if any(keys.values())
                else None
            )
        b = {**_load_blob(), **keys}
        try:
            _persist_v1(b)
            _blob = b
            _loaded = True
        except Exception as e:
            return str(e)
    return None


def oracle_origin(url: str) -> str:
    """Only send stored passwords to the HTTPS origin explicitly saved by the user."""
    parsed = urlsplit(url.strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Saved Oracle sign-in requires an HTTPS portal URL without embedded credentials.")
    port = parsed.port
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    return f"https://{host}:{port if port is not None else 443}"


def _read_oracle_credentials() -> dict[str, str]:
    import keyring
    from keyring.errors import KeyringError

    try:
        raw = keyring.get_password(KEYRING_SERVICE, ORACLE_CREDENTIALS)
        data = json.loads(raw) if raw else {}
        if not isinstance(data, dict) or any(not isinstance(v, str) for v in data.values()):
            raise ValueError("Invalid Oracle credential entry")
        if data and (
            not data.get("username", "").strip()
            or not data.get("password")
            or data.get("rejected", "") not in ("", "true")
            or oracle_origin(data.get("origin", "")) != data.get("origin")
        ):
            raise ValueError("Incomplete Oracle credential entry")
    except (KeyringError, OSError, RuntimeError, ValueError):
        raise RuntimeError(
            "Could not read Oracle sign-in from the system keychain. "
            "Unlock secure storage or save your credentials again in Settings."
        ) from None
    return data


def get_oracle_credentials() -> dict[str, str]:
    global _oracle_blob
    if _keychain_gated:
        return {}
    with _rlock:
        if _keychain_gated:
            return {}
        if _oracle_blob is None:
            _oracle_blob = _read_oracle_credentials()
        if isinstance(_oracle_blob, str):
            raise RuntimeError(_oracle_blob)
        return _oracle_blob.copy()


def _write_oracle_credentials(data: dict[str, str]) -> str | None:
    global _oracle_blob
    if _keychain_gated:
        return 'Open the "Secure storage" notice and choose Continue before changing Oracle sign-in.'
    import keyring

    try:
        keyring.set_password(KEYRING_SERVICE, ORACLE_CREDENTIALS, json.dumps(data))
    except Exception:
        return "Oracle sign-in was not saved: system keychain unavailable. No plain-text copy was written."
    _oracle_blob = data.copy()
    return None


def save_oracle_credentials(portal_url: str, username: str, password: str | None = None) -> str | None:
    """A blank replacement preserves the existing password only for the same account/origin."""
    with _rlock:
        origin = oracle_origin(portal_url)
        username = username.strip()
        if not username:
            raise ValueError("Enter an Oracle username or use Forget saved sign-in.")
        if not password:
            old = get_oracle_credentials()
            if old.get("origin") != origin or old.get("username") != username or not old.get("password"):
                raise ValueError("Enter a password when saving a new Oracle account or portal.")
            if old.get("rejected") == "true":
                raise ValueError("Oracle rejected the saved password. Enter your current password to re-enable sign-in.")
            password = old["password"]
        return _write_oracle_credentials({
            "origin": origin, "username": username, "password": password, "rejected": "",
        })


def mark_oracle_credentials_rejected(expected: dict[str, str]) -> str | None:
    global _oracle_blob
    with _rlock:
        current = get_oracle_credentials()
        if current != expected:
            return None
        rejected = {**current, "rejected": "true"}
        error = _write_oracle_credentials(rejected)
        # Suppress repeated attempts in this process even when persistence fails.
        _oracle_blob = rejected
        return error


def delete_oracle_credentials() -> str | None:
    global _oracle_blob
    with _rlock:
        if _keychain_gated:
            return 'Open the "Secure storage" notice and choose Continue before removing Oracle sign-in.'
        import keyring
        from keyring.errors import PasswordDeleteError

        try:
            keyring.delete_password(KEYRING_SERVICE, ORACLE_CREDENTIALS)
        except PasswordDeleteError:
            # Some backends also use this error for access failures: verify absence.
            try:
                remaining = keyring.get_password(KEYRING_SERVICE, ORACLE_CREDENTIALS)
            except Exception:
                return "Could not verify removal of Oracle sign-in from the system keychain."
            if remaining is not None:
                return "Could not remove Oracle sign-in from the system keychain."
        except Exception:
            return "Could not remove Oracle sign-in from the system keychain."
        _oracle_blob = {}
        return None


def delete_keychain_openai_key() -> str | None:
    with _rlock:
        if _keychain_gated:
            return 'Open the "Secure storage" notice and choose Continue before removing the OpenAI API key.'
        if get_keychain_openai_key() and set_keychain_openai_key("") is not None:
            return "Could not remove the saved OpenAI API key from the system keychain."
        return None


def clear_keychain_ai_keys() -> str | None:
    if _keychain_gated:
        return 'Open the "Secure storage" notice and choose Continue before removing AI provider keys.'
    if _update_ai_keys(openai_api_key="", gemini_api_key="", claude_api_key=""):
        return "Could not remove AI provider keys from the system keychain."
    return None


def delete_keychain_expense_password() -> str | None:
    return delete_oracle_credentials()
