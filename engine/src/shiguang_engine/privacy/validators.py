"""Pure validators shared by redaction and capture privacy rules."""

from __future__ import annotations

from datetime import datetime
import re


MAINLAND_PHONE_RE = re.compile(r"(?<![0-9A-Za-z_])1[3-9]\d{9}(?![0-9A-Za-z_])")
ID_CARD_RE = re.compile(r"(?<![0-9A-Za-z])\d{17}[0-9Xx](?![0-9A-Za-z])")
BANK_CARD_RE = re.compile(r"(?<![0-9A-Za-z])\d{16,19}(?![0-9A-Za-z])")

_ID_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID_CHECK_CHARS = "10X98765432"
KNOWN_BANK_PREFIXES = ("62", "60", "4", "5", "3")


def is_valid_luhn(value: str) -> bool:
    """Return whether a digit string passes the Luhn (MOD 10) check."""

    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        return False
    total = 0
    parity = len(value) % 2
    for index, character in enumerate(value):
        digit = ord(character) - 48
        if index % 2 == parity:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def is_valid_mainland_phone(value: str) -> bool:
    return isinstance(value, str) and MAINLAND_PHONE_RE.fullmatch(value) is not None


def is_valid_chinese_id(value: str) -> bool:
    """Validate an 18-character resident identity number including date and checksum."""

    if not isinstance(value, str) or len(value) != 18:
        return False
    body, check = value[:17], value[17].upper()
    if not body.isascii() or not body.isdigit() or check not in "0123456789X":
        return False
    try:
        birth = datetime.strptime(body[6:14], "%Y%m%d")
    except ValueError:
        return False
    if not 1900 <= birth.year <= 2100:
        return False
    expected = _ID_CHECK_CHARS[sum(int(digit) * weight for digit, weight in zip(body, _ID_WEIGHTS)) % 11]
    return check == expected


def is_bank_card_number(value: str) -> bool:
    return (
        isinstance(value, str)
        and 16 <= len(value) <= 19
        and value.isascii()
        and value.isdigit()
        and is_valid_luhn(value)
    )


def has_known_bank_prefix(value: str) -> bool:
    return isinstance(value, str) and value.startswith(KNOWN_BANK_PREFIXES)


def is_valid_bank_card(value: str) -> bool:
    return is_bank_card_number(value) and has_known_bank_prefix(value)
