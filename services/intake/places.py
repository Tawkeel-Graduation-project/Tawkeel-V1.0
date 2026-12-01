"""The client's city or governorate, read from their own words.

The small local model sometimes leaves ``city`` empty even when the client
wrote it ("… بعد أربع سنوات في القاهرة …", 2 Dec manual test), and the client
is then asked about a place they already gave. When the model gives no city,
the code looks for an Egyptian governorate or a main city in what the client
said, the way ``niche_from_keywords`` does for the case type.

Only Egyptian places, so the value is always one a lawyer here can act on.
"6 أكتوبر" needs its number: "أكتوبر" alone is a month, and "قناة السويس"
(the canal, often an employer) is not the city.
"""

from __future__ import annotations

import re

from services.intake.evidence import normalize_for_match

# Shown value -> the ways a client writes it (normalized before matching).
_PLACES: dict[str, tuple[str, ...]] = {
    # governorates
    "القاهرة": ("القاهرة", "قاهرة"),
    "الجيزة": ("الجيزة", "جيزة"),
    "الإسكندرية": ("الإسكندرية", "إسكندرية", "اسكندرية", "إسكندرية"),
    "القليوبية": ("القليوبية",),
    "الدقهلية": ("الدقهلية",),
    "الشرقية": ("الشرقية",),
    "الغربية": ("الغربية",),
    "المنوفية": ("المنوفية",),
    "البحيرة": ("البحيرة",),
    "كفر الشيخ": ("كفر الشيخ",),
    "دمياط": ("دمياط",),
    "بورسعيد": ("بورسعيد", "بور سعيد"),
    "الإسماعيلية": ("الإسماعيلية", "إسماعيلية", "الاسماعيلية"),
    "السويس": ("السويس",),
    "الفيوم": ("الفيوم",),
    "بني سويف": ("بني سويف", "بنى سويف"),
    "المنيا": ("المنيا",),
    "أسيوط": ("أسيوط", "اسيوط"),
    "سوهاج": ("سوهاج",),
    "قنا": ("قنا",),
    "الأقصر": ("الأقصر", "الاقصر", "أقصر"),
    "أسوان": ("أسوان", "اسوان"),
    "البحر الأحمر": ("البحر الأحمر",),
    "الوادي الجديد": ("الوادي الجديد",),
    "مطروح": ("مرسى مطروح", "مطروح"),
    "شمال سيناء": ("شمال سيناء",),
    "جنوب سيناء": ("جنوب سيناء",),
    # main cities (outside the capital of the same name)
    "6 أكتوبر": ("6 أكتوبر", "٦ أكتوبر", "السادس من أكتوبر", "ستة أكتوبر"),
    "العاشر من رمضان": ("العاشر من رمضان",),
    "المنصورة": ("المنصورة",),
    "طنطا": ("طنطا",),
    "الزقازيق": ("الزقازيق",),
    "المحلة الكبرى": ("المحلة الكبرى", "المحلة"),
    "شبين الكوم": ("شبين الكوم",),
    "بنها": ("بنها",),
    "شبرا الخيمة": ("شبرا الخيمة",),
    "دمنهور": ("دمنهور",),
    "الغردقة": ("الغردقة",),
    "شرم الشيخ": ("شرم الشيخ",),
    "العريش": ("العريش",),
    "حلوان": ("حلوان",),
}

# A name may carry a joined prefix: "بالقاهرة", "والجيزة", "فطنطا".
_PREFIX = r"(?:[وفبلك]{1,2})?"


def _pattern(spelling: str) -> re.Pattern[str]:
    name = re.escape(normalize_for_match(spelling))
    return re.compile(rf"(?:^|\s){_PREFIX}{name}(?=\s|$)")


# Names that contain a place but are not one.
_NOT_PLACES = re.compile(r"قناه السويس")

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (shown, _pattern(s)) for shown, spellings in _PLACES.items() for s in spellings
]


def city_from_words(texts: list[str]) -> str | None:
    """The first Egyptian city or governorate the client named, or None."""
    said = _NOT_PLACES.sub(" ", normalize_for_match(" ".join(t for t in texts if t)))
    if not said:
        return None
    best: tuple[int, str] | None = None
    for shown, pattern in _PATTERNS:
        m = pattern.search(said)
        if m and (best is None or m.start() < best[0]):
            best = (m.start(), shown)
    return best[1] if best else None
