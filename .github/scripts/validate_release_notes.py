import re
from pathlib import Path


def main() -> None:
    path = Path(".github/release-notes.md")
    try:
        version = Path("VERSION").read_text(encoding="utf-8").strip()
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise SystemExit(f"Cannot read release notes inputs: {exc}") from exc

    heading = f"# v{version}"
    if not version or not lines or lines[0] != heading:
        raise SystemExit(f"{path}: start with '{heading}' matching VERSION.")
    bullets = [line.rstrip() for line in lines[1:] if line.strip()]
    if not 1 <= len(bullets) <= 5 or any(
        not re.fullmatch(r"- \S.{0,139}", bullet) for bullet in bullets
    ):
        raise SystemExit(f"{path}: use 1 to 5 '- ' bullets, at most 140 characters each.")
    print("\n".join(bullets))


if __name__ == "__main__":
    main()
