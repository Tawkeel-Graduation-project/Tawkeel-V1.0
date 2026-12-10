"""The "why suggested" line under each matched lawyer (SCRUM-353, PRD C7).

A fixed Arabic template filled from the lawyer's own profile fields and the
match flags; no LLM and no client text (SCRUM-255: explanations use only
profile data). A missing field is left out, never guessed.
"""

from services.intake.niches import NICHE_LABELS, Niche
from services.matching.rules import Match

FALLBACK_AR = "محامٍ موثَّق على المنصة"
_SEP = "، "


def years_text(years: int | None) -> str | None:
    """Arabic number agreement: 1 سنة واحدة, 2 سنتين, 3-10 سنوات, 11+ سنة."""
    if not years or years < 1:
        return None
    if years == 1:
        return "خبرة سنة واحدة"
    if years == 2:
        return "خبرة سنتين"
    if years <= 10:
        return f"خبرة {years} سنوات"
    return f"خبرة {years} سنة"


def _fees(match: Match) -> str | None:
    low, high = match.candidate.fee_min, match.candidate.fee_max
    if low is not None and high is not None:
        text = f"أتعابه {low}–{high} ج.م"
    elif low is not None:
        text = f"أتعابه من {low} ج.م"
    elif high is not None:
        text = f"أتعابه حتى {high} ج.م"
    else:
        return None
    if match.nearest:
        return f"{text} (الأقرب لميزانيتك)"
    if match.within_budget:  # the lowest fee fits, not necessarily the highest
        return f"{text} وتبدأ في حدود ميزانيتك"
    return text


def _rating(rating: float | None) -> str | None:
    if rating is None:
        return None
    value = f"{rating:.1f}".removesuffix(".0")
    return f"تقييمه {value} من 5"


def explain(match: Match, *, niche: str | None) -> str:
    """One line, parts joined by "، ", in a fixed order."""
    parts: list[str | None] = []
    label = NICHE_LABELS.get(niche) if niche and niche != Niche.UNSURE else None
    if match.niche_match and label:
        parts.append(f"متخصص في {label}")
    parts.append(_fees(match))
    parts.append(years_text(match.candidate.years_experience))
    parts.append(_rating(match.candidate.rating))
    if match.candidate.city:
        parts.append(f"في {match.candidate.city}")
    line = _SEP.join(p for p in parts if p)
    return line or FALLBACK_AR
