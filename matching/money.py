"""Parse stated monetary amounts consistently across receipt and Oracle evidence."""
from __future__ import annotations

import math
import re
import unicodedata

from babel.numbers import get_currency_precision


def parse_amount(value: object, currency: str = "") -> float | None:
    """Read a single amount. Do not discard a refund sign or the decimal comma."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if -10**12 < value < 10**12 else None
    if not isinstance(value, str):
        return None
    s = unicodedata.normalize("NFKC", value).replace("−", "-").replace("’", "'").strip()
    s = "".join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in s if unicodedata.category(c) != "Cf")
    s = s.replace("٫", ".").replace("٬", ",")
    if any(symbol in s and currency and currency != code for symbol, code in (("€", "EUR"), ("₹", "INR"))):
        return None
    if len(s) > 80:
        return None
    # A separator followed by three digits is not always a thousands separator.
    places = get_currency_precision(currency) if currency else None
    unit = r"(?:[A-Za-z]{3}|[$€£¥₹])"
    s = re.sub(rf"^(?:{unit})\s*|\s*(?:{unit})$", "", s).strip()
    negative = s.startswith("(") and s.endswith(")")
    if negative:
        s = s[1:-1].strip()
    elif s.endswith("-"):
        negative, s = True, s[:-1].strip()
    elif s.startswith(("-", "+")):
        negative, s = s[0] == "-", s[1:].strip()
    s = re.sub(rf"^{unit}\s*", "", s)
    max_digits = max(2, places or 0)
    if currency in {"INR", "BDT", "NPR", "PKR"} and re.fullmatch(r"\d{1,2}(?:,\d{2})+,\d{3}(?:\.\d{1,2})?", s):
        s = s.replace(",", "")
    elif places in (3, 4) and re.fullmatch(rf"\d+[.,]\d{{{places}}}", s):
        s = s.replace(",", ".")
    elif places in (0, 2) and re.fullmatch(r"\d{1,3}([.,])\d{3}(?:\1\d{3})*", s):
        s = re.sub(r"[.,]", "", s)
    elif re.fullmatch(rf"\d{{1,3}}(?:[ '.,]\d{{3}})+[.,]\d{{1,{max_digits}}}", s):
        whole, fraction = re.split(rf"[.,](?=\d{{1,{max_digits}}}$)", s)
        if len(set(re.findall(r"\D", whole))) != 1 or s[len(whole)] in whole:
            return None
        s = re.sub(r"\D", "", whole) + "." + fraction
    elif re.fullmatch(r"\d{1,3}(?:[ ']\d{3})+", s):
        s = s.replace(" ", "").replace("'", "")
    elif re.fullmatch(r"\d+(?:[.,]\d{1,2})?", s):
        s = s.replace(",", ".")
    else:
        # Without locale information 1,234 and 1.234 can mean different amounts.
        return None
    amount = float(s)
    if not math.isfinite(amount) or amount >= 10**12:
        return None
    return -amount if negative else amount
