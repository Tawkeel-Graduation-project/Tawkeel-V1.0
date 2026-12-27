"""Egyptian mobile numbers (SCRUM-565): accepted as 01XXXXXXXXX, +201XXXXXXXXX
or 00201XXXXXXXXX (spaces, dashes and Arabic-Indic digits allowed), stored as
+201XXXXXXXXX. Prefixes 010, 011, 012 and 015 only."""

import re

PHONE_CHECK = r"phone IS NULL OR phone ~ '^\+201[0125][0-9]{8}$'"

# Phones typed on an Arabic keyboard: ٠١٢٣٤٥٦٧٨٩ and ۰۱۲۳۴۵۶۷۸۹.
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "0123456789" * 2)
_MOBILE = re.compile(r"(?:\+20|0020|0)(1[0125]\d{8})")


def normalize_phone(value: str) -> str:
    """The number as +201XXXXXXXXX; ValueError if it isn't an Egyptian mobile."""
    compact = re.sub(r"[\s\-]", "", value.translate(_DIGITS))
    match = _MOBILE.fullmatch(compact)
    if match is None:
        raise ValueError(
            "phone must be an Egyptian mobile number: 01XXXXXXXXX (010, 011, 012"
            " or 015), +201XXXXXXXXX or 00201XXXXXXXXX"
        )
    return f"+20{match.group(1)}"
