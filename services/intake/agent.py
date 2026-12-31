"""The intake agent loop (SCRUM-334): the model reads, the code asks.

One LLM call per client message returns an ``AgentProposal``: the fields the
client's message gives information for. The model does not choose or word
questions; a small local model did that badly (jargon, re-asking known
fields). Code then:

- validates every extracted value (niche from the controlled list, urgency
  from its enum, bounded text) and drops anything invalid;
- keeps a value only if the client's own words this turn support it
  (``services.intake.grounding``): no copied example city, no "لا يوجد" for
  fields never asked, no duration turned into a date (SCRUM-453);
- reads a short reply to the question just asked as its answer when the
  model skipped it;
- records a field as ``not_provided`` only when the client really said they
  don't know (never invented, never wiped by a model mistake);
- works out the case type from the story (model, else keywords) and never
  asks the client for it; the client can change it in the summary review;
- asks the next missing field with a fixed, plain-Arabic question;
- caps the number of questions so intake can never loop forever.

Intake ends for one of three reasons (``ExitReason``, SCRUM-336): every field
is provided or declined; the client says they have nothing more to add; or the
question cap is reached. A fourth, ``abandoned``, is applied from outside a
turn when the client stops answering (``close_abandoned``, SCRUM-337). Fields
still missing at the end become ``not_provided``, so the summary never
contains invented values.

If the model fails entirely, the client's answer is still stored for the field
that was asked about, so no answer is lost.

This module has no database code; ``services.intake.service`` persists state.
"""

import copy
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from services.intake.evidence import normalize_for_match
from services.intake.fields import (
    ALL_FIELDS,
    OPTIONAL_FIELDS,
    REQUIRED_FIELDS,
    FieldStatus,
    IntakeField,
    Urgency,
    question_for,
)
from services.intake.grounding import (
    STATED_URGENCY,
    documents_overlap,
    ground_documents,
    grounded,
    keep_in_field,
)
from services.intake.niches import NICHE_LABELS, Niche, parse_niche
from services.intake.places import city_from_words
from services.intake.prompts import build_messages
from services.llm.provider import BaseLLMProvider
from services.llm.structured import generate_structured

# Default question cap; the API passes Settings.intake_max_questions.
MAX_AGENT_QUESTIONS = 15
# Default inactivity before an open intake counts as abandoned (SCRUM-337);
# the API passes Settings.intake_abandon_after_hours.
ABANDON_AFTER = timedelta(hours=24)
MAX_VALUE_CHARS = 2000
# How many times a still-missing field may be asked before it becomes not_provided.
ASK_LIMIT_REQUIRED = 2
ASK_LIMIT_OPTIONAL = 1

OPENING_TEXT = "أهلاً بيك. هسألك كام سؤال قصير عشان أجهّز طلبك للمحامي."
CLOSING_TEXT = (
    "شكراً لك، اكتملت المعلومات المطلوبة. "
    "الخطوة التالية: مراجعة ملخص طلبك قبل إرساله لأي محامٍ."
)
# Intake ended before every required field was answered (client finished early
# or the question cap was hit): say what happens to the gaps.
CLOSING_TEXT_INCOMPLETE = (
    "شكراً لك، سنكتفي بهذا القدر من الأسئلة. "
    "المعلومات التي لم تُذكر ستظهر في الملخص على أنها «غير مذكور»، "
    "ويمكنك إضافتها عند مراجعة ملخص طلبك قبل إرساله لأي محامٍ."
)
# Sent by the "nothing more to add" button; also typed by clients.
CLIENT_FINISH_TEXT = "ليس لدي ما أضيفه."
# Intake closed for inactivity (SCRUM-337), with or without usable facts.
ABANDONED_TEXT = (
    "انتهت جلسة الأسئلة لعدم وجود نشاط لفترة طويلة. "
    "المعلومات التي لم تُذكر ستظهر في الملخص على أنها «غير مذكور»، "
    "ويمكنك إضافتها عند مراجعة ملخص طلبك قبل إرساله لأي محامٍ."
)
ABANDONED_EMPTY_TEXT = (
    "انتهت جلسة الأسئلة لعدم وجود نشاط لفترة طويلة قبل أن نعرف ما حدث معك. "
    "يمكنك بدء طلب جديد من المحادثة في أي وقت."
)
# The client wants to stop but hasn't said what happened yet.
FACTS_BEFORE_FINISH_TEXT = (
    "قبل ما نخلّص، المحامي محتاج على الأقل يعرف المشكلة باختصار. احكيلي إيه اللي حصل؟"
)


class ExitReason(StrEnum):
    """Why intake ended, stored at ``state["exit_reason"]`` (SCRUM-336)."""

    FIELDS_COMPLETE = "fields_complete"  # every field provided or declined
    CLIENT_FINISHED = "client_finished"  # client has nothing more to add
    MAX_QUESTIONS = "max_questions"  # question cap reached (safety net)
    ABANDONED = "abandoned"  # no activity for too long (SCRUM-337)


_DECLINE = re.compile(
    r"(مش عارف|معرفش|ما اعرفش|لا ?أعرف|لا ?اعرف|مش متأكد|غير متأكد|مش فاكر|"
    r"لا ?أتذكر|لا ?اتذكر|مش عايز|لا ?أريد|لا ?اريد|تخطي|تخطى|skip|لا ?يوجد|مفيش|"
    r"ماليش|ليس لدي|معنديش)",
    re.IGNORECASE,
)
# A whole message meaning "that's all / I have nothing more to add". Matched only
# against the entire message, so "بس كده" inside an answer is still an answer.
_CLIENT_DONE = re.compile(
    r"^[\s.!،؟?]*(?:"
    r"خلاص|كفاية|كفايه|بس|انتهيت|خلصت|"
    r"(?:خلاص )?(?:بس )?(?:كده|كدا|كدة)(?: بس)?(?: خلاص)?|"
    r"(?:كده|كدا|كدة) كفاي[ةه]|كفاي[ةه] (?:كده|كدا|كدة)|"
    r"(?:هذا|ده|دا|دي|هو ده|هي دي) كل "
    r"(?:شيء|شئ|حاجة|حاجه|حاجة عندي|ما لدي|ما عندي)|"
    r"(?:مفيش|معنديش|ماعنديش|ما عنديش) (?:حاجة|حاجه|حاجات|شيء) "
    r"(?:تاني[ةه]?|زيادة|زياده|أخرى|اخرى)|"
    r"(?:لا|لا يوجد) (?:شيء|شئ) (?:آخر|اخر)|"
    r"ليس لدي (?:ما أضيفه|ما اضيفه|شيء آخر|شيء اخر|المزيد)|"
    r"(?:that'?s|that is) (?:all|it)|nothing (?:else|more)|i'?m done|done"
    r")[\s.!،؟?]*$",
    re.IGNORECASE,
)
# A question back to us, typed without «؟» (SCRUM-605). Matched on normalized
# text and only at the start, with openings that are not also answers:
# «ممكن اجيب العقد» and «هو العقد اللي مضيته» name documents.
_QUESTION_OPENING = re.compile(
    r"^(?:(?:طيب|طب|لو سمحت|معلش|بس) )*(?:"
    r"هل|ليه|لماذا|ازاي|كيف|"
    r"(?:ممكن|عايز|عايزه|عاوز|عاوزه|حابب|حابه) (?:اعرف|افهم|اسال)|"
    r"(?:هو )?(?:انا )?(?:لازم|محتاج|محتاجه|المفروض) (?:اجيب|ابعت|اقدم)|"
    r"هو (?:انتو|انتوا|انتم|حضرتك|ليه|لازم|ينفع|ممكن)"
    r")(?: |$)"
)
# The client also says what they have, so the message is still an answer.
_HAS_DOCUMENTS = re.compile(r"(?:^| )و?(?:معايا|معاي|معي|عندي|لدي)(?: |$)")
_DIGIT = re.compile(r"[0-9٠-٩]")
# Short replies longer than this are treated as answers, not as "don't know".
MAX_DECLINE_CHARS = 40

# Everyday words per niche, used only when the model proposes no niche
# (SCRUM-455). Matched on normalized text; the niche with most hits wins.
_NICHE_KEYWORDS: dict[Niche, tuple[str, ...]] = {
    Niche.PERSONAL_STATUS: (
        "طلاق",
        "خلع",
        "حضانه",
        "حضانة",
        "نفقه",
        "نفقة",
        "زواج",
        "جواز",
        "متجوز",
        "مراتي",
        "جوزي",
        "زوجي",
        "زوجتي",
        "رؤيه",
        "ميراث",
        "ورث",
    ),
    Niche.LABOR: (
        "رفدني",
        "رفدوني",
        "اترفدت",
        "فصلني",
        "فصلوني",
        "مرتب",
        "راتب",
        "صاحب الشغل",
        "صاحب العمل",
        "تامينات",
        "مكافاه نهايه الخدمه",
    ),
    Niche.REAL_ESTATE: (
        "ايجار",
        "الشقه",
        "شقتي",
        "عقار",
        "المالك",
        "صاحب البيت",
        "اخلاء",
        "طردني من",
        "عقد الايجار",
    ),
    Niche.ECONOMIC: ("شيك", "ابتزاز", "اختراق", "هاكر", "نصب علي النت"),
    Niche.CRIMINAL: (
        "بيتهموني",
        "اتهموني",
        "متهم",
        "اتهام",
        "محضر",
        "بلاغ",
        "نيابه",
        "سرق",
        "ضربني",
        "اعتداء",
        "قبض",
        "حبس",
        "تهديد",
        "اهمال طبي",
        "خطا طبي",
        "بالاهمال",
    ),
    Niche.COMMERCIAL: ("شريكي", "تجاري", "بضاعه", "توريد", "فاتوره"),
    Niche.TAX_CUSTOMS: ("ضريبه", "ضرايب", "ضرائب", "جمارك", "جمرك"),
    Niche.ADMINISTRATIVE: ("قرار اداري", "مجلس الدوله", "موظف حكومي", "ترخيص"),
    Niche.INTELLECTUAL_PROPERTY: ("علامه تجاريه", "براءه اختراع", "حقوق نشر"),
}
# Words too common to decide alone: most employees mention «شركه» too
# (SCRUM-690). They count only when no niche above has a hit.
_WEAK_NICHE_KEYWORDS: dict[Niche, tuple[str, ...]] = {
    Niche.COMMERCIAL: ("شركه",),
}
# A keyword may come with a leading «و» ("and"): «ورفدوني», «ومرتبي».
_KEYWORD_PREFIXES = ("", "و")
_NONE_ANSWER = re.compile(r"^(لا ?يوجد|مفيش|معنديش|ليس لدي|لا شيء|لا)[\s.!،]*$")
# Fields where "none" is itself an answer ("I have no documents").
_NONE_IS_ANSWER = {IntakeField.DOCUMENTS, IntakeField.DEADLINES}
# Our urgency question says «الموضوع مستعجل؟ … ولا مش مستعجل؟», so its own
# words must be understood (SCRUM-453): «مستعجل», «ايوة», «لا»... "Not urgent"
# is checked first because it contains the urgent words.
_YES = r"(?:ايوه|ايوة|أيوه|أيوة|ايوا|أيوا|اه|آه|ايه|نعم|اكيد|أكيد)"
_NO = r"(?:لا|لأ|لاء|لاا|لا خالص)"
_URGENCY_WORDS: list[tuple[Urgency, re.Pattern[str]]] = [
    (
        Urgency.NORMAL,
        re.compile(
            r"(مش عاجل|غير عاجل|مش مستعجل|غير مستعجل|مش ضروري|براحت|"
            rf"^\s*{_NO}[\s.!،]*$)"
        ),
    ),
    (
        Urgency.URGENT,
        re.compile(
            r"(مستعجل|عاجل|ضروري|أيام|ايام|بكرة|بكره|غدا|غداً|النهارده|حالا|فورا|"
            rf"^\s*{_YES}[\s.!،]*$)"
        ),
    ),
    (Urgency.SOON, re.compile(r"(أسبوع|اسبوع|أسابيع|اسابيع|شهر)")),
]
# Urgency the client states outright. A story's durations ("اخدت اجازة اسبوع")
# are not urgency, so the model's urgency is kept only with one of these words
# or as the answer to the urgency question.
_EXPLICIT_URGENCY = re.compile(
    r"(مستعجل|عاجل|ضروري|حالا|فورا|بسرعه|بسرعة|بكرة|بكره|غدا|جلسه|جلسة|"
    r"مش مستعجل|براحت)"
)
# A reply this short to the question just asked is read by the code as the
# answer to that question when the model did not fill it (SCRUM-453).
MAX_DIRECT_ANSWER_CHARS = 40


# --- what the model returns -------------------------------------------------


class ProposedFields(BaseModel):
    facts: str | None = None
    niche: str | None = None
    parties: str | None = None
    key_dates: str | None = None
    urgency: str | None = None
    city: str | None = None
    budget: str | None = None
    documents: str | None = None
    deadlines: str | None = None
    preferred_times: str | None = None

    model_config = ConfigDict(extra="forbid")


class AgentProposal(BaseModel):
    """What the model reads from one client message: fields and declines.

    Older proposals also had action/target_field/question; extra keys are
    ignored so recorded outputs still parse.
    """

    fields: ProposedFields = Field(default_factory=ProposedFields)
    declined: list[str] = Field(default_factory=list, max_length=len(ALL_FIELDS))

    model_config = ConfigDict(extra="ignore")


# --- state ------------------------------------------------------------------


def new_intake_state() -> dict[str, Any]:
    """Empty intake state stored at ``workflow.state["intake"]``."""
    return {
        "fields": {
            f.value: {"status": FieldStatus.MISSING.value, "value": None}
            for f in ALL_FIELDS
        },
        "turns": [],
        "asked": {},
        "agent_questions": 0,
        "complete": False,
        "exit_reason": None,
    }


def is_client_done(text: str | None) -> bool:
    """True if the whole message says the client has nothing more to add."""
    return bool(text) and bool(_CLIENT_DONE.match(" ".join(text.split())))


def is_question(text: str | None) -> bool:
    """True if the message asks us something instead of answering."""
    raw = (text or "").strip()
    if raw.endswith(("؟", "?")):
        return True
    words = normalize_for_match(raw)
    return bool(_QUESTION_OPENING.match(words)) and not _HAS_DOCUMENTS.search(words)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _status(fields: dict, f: IntakeField) -> FieldStatus:
    return FieldStatus(fields[f.value]["status"])


def _set(fields: dict, f: IntakeField, status: FieldStatus, value: str | None) -> None:
    fields[f.value] = {"status": status.value, "value": value}


def _clean_text(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    text = " ".join(raw.split())
    return text[:MAX_VALUE_CHARS] or None


def _parse_urgency(raw: object) -> Urgency | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip().lower()
    for u in Urgency:
        if text == u.value:
            return u
    for u, pattern in _URGENCY_WORDS:
        if pattern.search(text):
            return u
    return None


def _niche_from_text(text: str) -> Niche | None:
    direct = parse_niche(text)
    if direct is not None:
        return direct
    for niche, label in NICHE_LABELS.items():
        if label.split(" (")[0] in text:
            return niche
    return None


def is_real_decline(text: str | None) -> bool:
    """The client really said "don't know / won't say / skip".

    A message with a number in it ("من ٣ ايام مش فاكر التاريخ") carries an
    answer, so it is never a decline (SCRUM-453/454).
    """
    return bool(text) and bool(_DECLINE.search(text)) and not _DIGIT.search(text)


def niche_from_keywords(texts: list[str]) -> Niche | None:
    """Best-guess niche from everyday words, or None if nothing is clear."""
    said = f" {normalize_for_match(' '.join(texts))} "

    def hits(words: tuple[str, ...]) -> int:
        return sum(
            any(f" {p}{normalize_for_match(w)}" in said for p in _KEYWORD_PREFIXES)
            for w in words
        )

    for table in (_NICHE_KEYWORDS, _WEAK_NICHE_KEYWORDS):
        scores = {niche: hits(words) for niche, words in table.items()}
        best = max(scores.values(), default=0)
        if best:
            return next(n for n, score in scores.items() if score == best)
    return None


def _validated_value(f: IntakeField, raw: object) -> str | None:
    """A value the code accepts for this field, or None to drop it."""
    if f is IntakeField.NICHE:
        niche = parse_niche(raw)
        return niche.value if niche is not None else None
    if f is IntakeField.URGENCY:
        urgency = _parse_urgency(raw)
        return urgency.value if urgency is not None else None
    return _clean_text(raw)


# --- one turn ---------------------------------------------------------------


@dataclass
class TurnOutcome:
    state: dict[str, Any]
    agent_message: str
    target_field: str | None
    complete: bool
    # "template": the code's question for the next field;
    # "closing": intake finished.
    source: Literal["template", "closing"]
    model_ok: bool
    changed_fields: list[str] = field(default_factory=list)
    overrides: list[str] = field(default_factory=list)
    # Set when complete: why intake ended (an ``ExitReason`` value).
    exit_reason: str | None = None
    # True when the model was not called because the client only said they are
    # done: ``model_ok`` is False then, but nothing failed (SCRUM-689).
    model_skipped: bool = False


def _apply_proposal(
    fields: dict,
    proposal: AgentProposal,
    last_target: IntakeField | None,
    client_text: str | None,
    said: list[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Merge validated, grounded values and declines into ``fields``.

    ``client_text``: the client's message this turn (None on the opening
    turn). The model's declines are kept only if that message really says
    "don't know"; otherwise a real answer could be wiped (SCRUM-453).
    ``said``: the client's words this turn (their message, or on the opening
    turn their chat messages). A value is kept only if those words support it
    (``services.intake.grounding``); None skips that check.

    Returns (changed field keys, dropped keys: invalid, or "ungrounded:<key>").
    """
    changed: list[str] = []
    dropped: list[str] = []
    said_text = " ".join(said or [])
    for f in ALL_FIELDS:
        raw = getattr(proposal.fields, f.value)
        if raw is None:
            continue
        value = _validated_value(f, raw)
        if value is None:
            dropped.append(f.value)
            continue
        current = fields[f.value]
        if (
            current["status"] == FieldStatus.PROVIDED.value
            and current["value"] == value
        ):
            continue  # the model repeated the form back: nothing new
        if said is not None:
            if f is IntakeField.URGENCY:
                ok = last_target is IntakeField.URGENCY or bool(
                    _EXPLICIT_URGENCY.search(said_text)
                )
            elif f is IntakeField.NICHE:
                ok = True  # inferred from the story, checked against the list
            else:
                ok = grounded(f, value, said)
            if not ok:
                dropped.append(f"ungrounded:{f.value}")
                continue
            # The client's words, but meant for another field.
            in_field = keep_in_field(f, value)
            if in_field is None:
                dropped.append(f"wrong_field:{f.value}")
                continue
            if in_field != value:
                dropped.append(f"trimmed:{f.value}")
                value = in_field
            if f is IntakeField.DOCUMENTS:
                # Only the documents the client mentioned (SCRUM-605).
                mentioned = ground_documents(value, said_text)
                if mentioned is None:
                    dropped.append(f"ungrounded:{f.value}")
                    continue
                if mentioned != value:
                    dropped.append(f"ungrounded_part:{f.value}")
                    value = mentioned
                    if last_target is f and not is_question(client_text):
                        # A part may fail only because the model reworded it
                        # («الفواتير» -> «فاتورة»). The client was answering
                        # this question, so keep their own words instead.
                        own = _validated_value(f, client_text)
                        value = (own and keep_in_field(f, own)) or mentioned
        if f is IntakeField.NICHE and value == Niche.UNSURE.value:
            # Unclear niche stays missing so the client is shown the list,
            # unless they were already asked to choose.
            if last_target is IntakeField.NICHE:
                _set(fields, f, FieldStatus.NOT_PROVIDED, None)
                changed.append(f.value)
            continue
        _set(fields, f, FieldStatus.PROVIDED, value)
        changed.append(f.value)

    declines_allowed = is_real_decline(client_text)
    for key in proposal.declined:
        try:
            f = IntakeField(key)
        except ValueError:
            dropped.append(str(key))
            continue
        if not declines_allowed:
            dropped.append(f"decline:{f.value}")
            continue
        if f.value not in changed and _status(fields, f) is FieldStatus.MISSING:
            _set(fields, f, FieldStatus.NOT_PROVIDED, None)
            changed.append(f.value)
    return changed, dropped


def _apply_raw_answer(fields: dict, target: IntakeField, text: str) -> list[str]:
    """Model failed: store the client's answer for the field that was asked."""
    if _status(fields, target) is not FieldStatus.MISSING:
        return []
    if _NONE_ANSWER.match(text.strip()) and target in _NONE_IS_ANSWER:
        _set(fields, target, FieldStatus.PROVIDED, "لا يوجد")
        return [target.value]
    if len(text) <= MAX_DECLINE_CHARS and is_real_decline(text):
        _set(fields, target, FieldStatus.NOT_PROVIDED, None)
        return [target.value]
    if target is IntakeField.NICHE:
        niche = _niche_from_text(text)
        if niche is None or niche is Niche.UNSURE:
            return []
        _set(fields, target, FieldStatus.PROVIDED, niche.value)
        return [target.value]
    value = _validated_value(target, text)
    if value is None:
        return []
    _set(fields, target, FieldStatus.PROVIDED, value)
    return [target.value]


def _limit(f: IntakeField) -> int:
    return ASK_LIMIT_OPTIONAL if f in OPTIONAL_FIELDS else ASK_LIMIT_REQUIRED


def _give_up_exhausted(fields: dict, asked: dict[str, int]) -> list[str]:
    """Fields asked their maximum number of times and still missing -> not_provided."""
    changed = []
    for f in ALL_FIELDS:
        if _status(fields, f) is FieldStatus.MISSING and asked.get(
            f.value, 0
        ) >= _limit(f):
            _set(fields, f, FieldStatus.NOT_PROVIDED, None)
            changed.append(f.value)
    return changed


# Fields the client is asked about, in order. The case type is never asked.
ASKED_FIELDS: tuple[IntakeField, ...] = tuple(
    f for f in REQUIRED_FIELDS + OPTIONAL_FIELDS if f is not IntakeField.NICHE
)


def next_missing(fields: dict) -> IntakeField | None:
    """The field the code asks about next (required first, in order).

    The case type is not in this list: it is inferred, and if still unknown
    when intake ends it becomes "not provided" for the client to set.
    """
    for f in ASKED_FIELDS:
        if _status(fields, f) is FieldStatus.MISSING:
            return f
    return None


def _exit_reason(
    fields: dict, questions_asked: int, client_done: bool, max_questions: int
) -> ExitReason | None:
    """Why intake should end now, or None to keep asking.

    The client may stop at any time, except before saying what happened:
    FACTS must be provided or already given up on (asked ``ASK_LIMIT_REQUIRED``
    times), so a lawyer never receives an empty request.
    """
    if next_missing(fields) is None:
        return ExitReason.FIELDS_COMPLETE
    if client_done and _status(fields, IntakeField.FACTS) is not FieldStatus.MISSING:
        return ExitReason.CLIENT_FINISHED
    if questions_asked >= max_questions:
        return ExitReason.MAX_QUESTIONS
    return None


def _close_missing(fields: dict) -> list[str]:
    """Mark every field still missing as not_provided (never invented)."""
    changed = []
    for f in ALL_FIELDS:
        if _status(fields, f) is FieldStatus.MISSING:
            _set(fields, f, FieldStatus.NOT_PROVIDED, None)
            changed.append(f.value)
    return changed


def _client_turns(state: dict[str, Any]) -> list[str]:
    return [
        str(t.get("content") or "") for t in state["turns"] if t["role"] == "client"
    ]


def _last_target(state: dict[str, Any]) -> IntakeField | None:
    for turn in reversed(state["turns"]):
        if turn["role"] == "agent":
            try:
                return IntakeField(turn.get("field") or "")
            except ValueError:
                return None
    return None


async def run_turn(
    provider: BaseLLMProvider,
    state: dict[str, Any],
    client_message: str | None,
    *,
    opening_context: list[str] | None = None,
    max_questions: int = MAX_AGENT_QUESTIONS,
) -> TurnOutcome:
    """Process one client message (or the opening turn) and return the next step.

    ``state`` is not mutated; the returned ``TurnOutcome.state`` replaces it.
    ``opening_context``: the client's own messages from the legal chat, used
    to pre-fill fields on the opening turn (assistant answers are never used).
    ``max_questions``: the question cap; reaching it ends intake.
    """
    new = copy.deepcopy(state)
    fields: dict = new["fields"]
    asked: dict[str, int] = new["asked"]
    last_target = _last_target(new)

    opening = client_message is None
    client_done = not opening and is_client_done(client_message)
    if opening:
        source_text = "\n".join(t for t in (opening_context or []) if t.strip())
    else:
        source_text = client_message
        new["turns"].append(
            {"role": "client", "content": client_message, "field": None, "at": _now()}
        )

    proposal: AgentProposal | None = None
    changed: list[str] = []
    overrides: list[str] = []
    # A bare "that's all" carries no field value, so the model is not asked
    # (it could otherwise store "بس كده" as the answer to the last question).
    if source_text.strip() and not client_done:
        result = await generate_structured(
            provider,
            build_messages(
                fields,
                state["turns"],
                source_text,
                last_target=(last_target.value if last_target else None),
            ),
            AgentProposal,
        )
        if result.ok and result.value is not None:
            proposal = result.value
            changed, dropped = _apply_proposal(
                fields,
                proposal,
                last_target,
                None if opening else client_message,
                said=list(opening_context or []) if opening else [client_message or ""],
            )
            overrides += [f"dropped_invalid:{d}" for d in dropped]
            # A short "don't know" to the question just asked is final, even
            # when the model missed it, so it is not asked again (SCRUM-456).
            if (
                last_target is not None
                and not opening
                and _status(fields, last_target) is FieldStatus.MISSING
                and len((client_message or "").strip()) <= MAX_DECLINE_CHARS
                and (
                    is_real_decline(client_message)
                    or (
                        last_target in _NONE_IS_ANSWER
                        and _NONE_ANSWER.match((client_message or "").strip())
                    )
                )
            ):
                changed += _apply_raw_answer(fields, last_target, client_message or "")
                overrides.append(f"decline_by_code:{last_target.value}")
            # A short reply to the question just asked is its answer, even when
            # the model skipped it («مستعجل» to the urgency question).
            elif (
                last_target is not None
                and last_target is not IntakeField.FACTS
                and not opening
                and _status(fields, last_target) is FieldStatus.MISSING
                and len((client_message or "").strip()) <= MAX_DIRECT_ANSWER_CHARS
                and not is_question(client_message)
            ):
                by_code = _apply_raw_answer(fields, last_target, client_message or "")
                if by_code:
                    changed += by_code
                    overrides.append(f"answer_by_code:{last_target.value}")
            # A longer answer to the documents question whose documents were
            # all reworded by the model («الكونتراكت» -> «عقد العمل»): keep the
            # client's own words, but only if the model's list shares a word
            # with them, so unrelated long text is not saved.
            elif (
                last_target is IntakeField.DOCUMENTS
                and not opening
                and _status(fields, last_target) is FieldStatus.MISSING
                and f"ungrounded:{last_target.value}" in dropped
                and not is_question(client_message)
            ):
                own = _validated_value(last_target, client_message)
                own = own and keep_in_field(last_target, own)
                if own and documents_overlap(proposal.fields.documents or "", own):
                    _set(fields, last_target, FieldStatus.PROVIDED, own)
                    changed.append(last_target.value)
                    overrides.append(f"own_words:{last_target.value}")
        elif last_target is not None and not opening:
            changed = _apply_raw_answer(fields, last_target, client_message or "")

    # The client said how urgent it is inside a longer message ("والأمر عاجل
    # خلال أيام") but the model left urgency empty or put it elsewhere: read
    # it from the client's own words. Durations in the story don't count.
    # Not on the opening turn: chat questions ("لازم يدفعلي فوراً؟") are not
    # the client saying how urgent their case is.
    if (
        not client_done
        and not opening
        and _status(fields, IntakeField.URGENCY) is FieldStatus.MISSING
        and source_text.strip()
    ):
        stated = STATED_URGENCY.search(source_text)
        if stated:
            # Parse the stated phrase and what follows it ("عاجل خلال أيام").
            urgency = _parse_urgency(source_text[stated.start() : stated.end() + 30])
            if urgency is not None:
                _set(fields, IntakeField.URGENCY, FieldStatus.PROVIDED, urgency.value)
                changed.append(IntakeField.URGENCY.value)
                overrides.append("urgency_from_words")

    # No niche from the model: try clear everyday words before asking the
    # client to pick from the list (SCRUM-455).
    if _status(fields, IntakeField.NICHE) is FieldStatus.MISSING:
        said = [*(opening_context or []), *_client_turns(new)]
        guessed = niche_from_keywords(said)
        if guessed is not None:
            _set(fields, IntakeField.NICHE, FieldStatus.PROVIDED, guessed.value)
            changed.append(IntakeField.NICHE.value)
            overrides.append("niche_from_keywords")

    # No city from the model, though the client named one ("… في القاهرة …"):
    # read it from their words so they are not asked again (2 Dec test).
    if _status(fields, IntakeField.CITY) is FieldStatus.MISSING:
        city = city_from_words([*(opening_context or []), *_client_turns(new)])
        if city is not None:
            _set(fields, IntakeField.CITY, FieldStatus.PROVIDED, city)
            changed.append(IntakeField.CITY.value)
            overrides.append("city_from_words")
    if client_done:
        overrides.append("client_finished")

    # A field asked about that is still missing counts against its limit.
    changed += _give_up_exhausted(fields, asked)
    model_ok = proposal is not None

    exit_reason = _exit_reason(
        fields, new["agent_questions"], client_done, max_questions
    )
    if exit_reason is not None:
        changed += _close_missing(fields)
        if exit_reason is ExitReason.MAX_QUESTIONS:
            overrides.append("max_questions_reached")
        closing = (
            CLOSING_TEXT
            if exit_reason is ExitReason.FIELDS_COMPLETE
            or not any(
                _status(fields, f) is FieldStatus.NOT_PROVIDED
                for f in REQUIRED_FIELDS
                if f is not IntakeField.NICHE  # inferred, never asked
            )
            else CLOSING_TEXT_INCOMPLETE
        )
        new["complete"] = True
        new["exit_reason"] = exit_reason.value
        new["turns"].append(
            {"role": "agent", "content": closing, "field": None, "at": _now()}
        )
        return TurnOutcome(
            state=new,
            agent_message=closing,
            target_field=None,
            complete=True,
            source="closing",
            model_ok=model_ok,
            changed_fields=sorted(set(changed)),
            overrides=overrides,
            exit_reason=exit_reason.value,
            model_skipped=client_done,
        )

    if client_done:
        # Only reached while FACTS is still missing: ask for it before stopping.
        overrides.append("finish_deferred:facts_missing")
        target, question = IntakeField.FACTS, FACTS_BEFORE_FINISH_TEXT
    else:
        target = next_missing(fields)  # not None: intake has not ended
        assert target is not None
        niche = fields[IntakeField.NICHE.value]
        question = question_for(
            target, niche["value"] if niche["status"] == "provided" else None
        )

    message = f"{OPENING_TEXT}\n{question}" if opening else question
    asked[target.value] = asked.get(target.value, 0) + 1
    new["agent_questions"] += 1
    new["turns"].append(
        {"role": "agent", "content": message, "field": target.value, "at": _now()}
    )
    return TurnOutcome(
        state=new,
        agent_message=message,
        target_field=target.value,
        complete=False,
        source="template",
        model_ok=model_ok,
        changed_fields=sorted(set(changed)),
        overrides=overrides,
        model_skipped=client_done,
    )


# --- abandonment (SCRUM-337) -------------------------------------------------


def last_activity_at(state: dict[str, Any]) -> datetime | None:
    """When the client or agent last spoke in this intake, if recorded."""
    for turn in reversed(state.get("turns", [])):
        at = turn.get("at")
        if isinstance(at, str):
            try:
                parsed = datetime.fromisoformat(at)
            except ValueError:
                continue
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def close_abandoned(state: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Close an intake the client stopped answering (SCRUM-337).

    Same rule as the client finishing (SCRUM-336): what was said is kept and
    everything else becomes ``not_provided``. Without the facts there is
    nothing for a lawyer to read, so the intake is not usable.

    Returns ``(new_state, usable)``. ``usable`` intakes go to summary review;
    the others should be marked failed so the client can start again.
    ``state`` is not mutated.
    """
    new = copy.deepcopy(state)
    fields = new["fields"]
    usable = _status(fields, IntakeField.FACTS) is FieldStatus.PROVIDED
    if usable:
        _close_missing(fields)
        new["complete"] = True
    new["exit_reason"] = ExitReason.ABANDONED.value
    new["turns"].append(
        {
            "role": "agent",
            "content": ABANDONED_TEXT if usable else ABANDONED_EMPTY_TEXT,
            "field": None,
            "at": _now(),
        }
    )
    return new, usable
