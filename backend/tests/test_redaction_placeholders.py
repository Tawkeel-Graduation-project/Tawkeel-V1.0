"""Placeholder mapping per conversation and case (SCRUM-532).

In-memory store and a fake detector; the database store is in
``test_redaction_integration.py``.
"""

import asyncio
import logging
import uuid

import pytest
from redaction_fakes import FakeDetector
from services.llm.models import LLMMessage
from services.llm.redaction import (
    LABELS,
    EntityType,
    InMemoryPlaceholderStore,
    PlaceholderFilter,
    current_scope,
    in_redaction_scope,
    redaction_context,
    redaction_scope,
)
from services.llm.redaction.normalize import lookup_key, normalize
from services.llm.redaction.scope import RedactionScope, in_scope, scope_for

NAME = "أحمد محمود"
OTHER = "منى علي"
PHONE = "01012345678"
NID = "29801011234567"
EMAIL = "Ahmed.Mahmoud@example.com"
ADDRESS = "15 شارع النصر، طنطا"
CASE_NUM = "٢٣٤٥ لسنة ٢٠٢٥"
IBAN = "EG380019000500000000263180002"

VALUES = {
    NAME: EntityType.PERSON,
    OTHER: EntityType.PERSON,
    PHONE: EntityType.PHONE,
    NID: EntityType.NATIONAL_ID,
    EMAIL: EntityType.EMAIL,
    ADDRESS: EntityType.ADDRESS,
    CASE_NUM: EntityType.CASE_NUMBER,
    IBAN: EntityType.IBAN,
}


def make_filter(values=None, store=None):
    detector = FakeDetector(VALUES if values is None else values)
    return PlaceholderFilter(detector, store or InMemoryPlaceholderStore()), detector


def sent(call) -> str:
    return "\n".join(m.content for m in call.messages)


CONV = uuid.uuid4()


# --- labels and placeholders ----------------------------------------------------


def test_every_type_has_an_arabic_label_and_a_neutral_word() -> None:
    assert set(LABELS) == set(EntityType)
    assert {e: LABELS[e].label for e in EntityType} == {
        EntityType.PERSON: "شخص",
        EntityType.PHONE: "هاتف",
        EntityType.NATIONAL_ID: "رقم_قومي",
        EntityType.EMAIL: "بريد",
        EntityType.ADDRESS: "عنوان",
        EntityType.CASE_NUMBER: "رقم_قضية",
        EntityType.IBAN: "آيبان",
    }
    for entry in LABELS.values():
        assert entry.neutral and "[" not in entry.neutral and "_" not in entry.neutral


def test_each_type_gets_its_own_placeholder() -> None:
    f, _ = make_filter()
    text = (
        f"أنا {NAME}، هاتفي {PHONE}، رقمي القومي {NID}، بريدي {EMAIL}، "
        f"عنواني {ADDRESS}، الدعوى {CASE_NUM}، وحسابي {IBAN}"
    )
    with redaction_scope("conversation", CONV):
        call = f.prepare([LLMMessage.user(text)])
    assert call.messages[0].content == (
        "أنا [شخص_1]، هاتفي [هاتف_1]، رقمي القومي [رقم_قومي_1]، "
        "بريدي [بريد_1]، عنواني [عنوان_1]، الدعوى [رقم_قضية_1]، وحسابي [آيبان_1]"
    )


def test_numbering_per_type_and_same_value_same_placeholder() -> None:
    f, _ = make_filter()
    with redaction_scope("conversation", uuid.uuid4()):
        call = f.prepare([LLMMessage.user(f"{NAME} و{OTHER} ثم {NAME} و{PHONE}")])
    assert call.messages[0].content == "[شخص_1] و[شخص_2] ثم [شخص_1] و[هاتف_1]"


def test_same_person_same_placeholder_in_every_turn() -> None:
    f, _ = make_filter()
    scope = uuid.uuid4()
    with redaction_scope("conversation", scope):
        first = f.prepare([LLMMessage.user(f"اسمي {NAME}")])
        second = f.prepare([LLMMessage.user(f"وزميلي {OTHER}")])
        third = f.prepare([LLMMessage.user(f"{OTHER} اشتكى {NAME}")])
    assert first.messages[0].content == "اسمي [شخص_1]"
    assert second.messages[0].content == "وزميلي [شخص_2]"
    assert third.messages[0].content == "[شخص_2] اشتكى [شخص_1]"


@pytest.mark.parametrize(
    ("entity_type", "first", "later"),
    [
        (EntityType.PERSON, "أحمد محمود", "  احمد   محمود "),
        (EntityType.PERSON, "إيمان", "ايمان"),
        (EntityType.PERSON, "آمال", "امال"),
        (EntityType.PERSON, "فاطمة", "فاطمه"),
        (EntityType.PERSON, "مصطفى", "مصطفي"),
        (EntityType.PERSON, "مُحَمَّد", "محمد"),
        (EntityType.PHONE, "01012345678", "٠١٠١٢٣٤٥٦٧٨"),
        (EntityType.PHONE, "010 1234 5678", "01012345678"),
        (EntityType.NATIONAL_ID, "٢٩٨٠١٠١١٢٣٤٥٦٧", "29801011234567"),
        (EntityType.EMAIL, "Ahmed@Example.com", "ahmed@example.com"),
        (EntityType.CASE_NUMBER, "٢٣٤٥ لسنة ٢٠٢٥", "2345  لسنه  2025"),
        (EntityType.CASE_NUMBER, "١٢٣ / ٢٠٢٥", "123/2025"),
        (
            EntityType.IBAN,
            "EG38 0019 0005 0000 0000 2631 8000 2",
            "eg380019000500000000263180002",
        ),
        (
            EntityType.IBAN,
            "EG٣٨٠٠١٩٠٠٠٥٠٠٠٠٠٠٠٠٢٦٣١٨٠٠٠٢",
            "EG380019000500000000263180002",
        ),
    ],
)
def test_normalised_variants_share_a_placeholder(entity_type, first, later) -> None:
    assert normalize(entity_type, first) == normalize(entity_type, later)
    assert lookup_key(entity_type, first) == lookup_key(entity_type, later)
    f, _ = make_filter({first: entity_type, later: entity_type})
    with redaction_scope("conversation", uuid.uuid4()):
        a = f.prepare([LLMMessage.user(f"قال {first} شيئاً")])
        b = f.prepare([LLMMessage.user(f"ثم قال {later} شيئاً")])
    placeholder = a.messages[0].content.split()[1]
    assert placeholder == f"[{LABELS[entity_type].label}_1]"
    assert placeholder in b.messages[0].content
    assert later.strip() not in b.messages[0].content


def test_lookup_key_is_a_hash_not_the_value() -> None:
    key = lookup_key(EntityType.NATIONAL_ID, NID)
    assert len(key) == 64 and NID not in key
    assert lookup_key(EntityType.PERSON, NAME) != lookup_key(EntityType.PERSON, OTHER)


def test_conversations_and_cases_never_share_a_mapping() -> None:
    store = InMemoryPlaceholderStore()
    f, _ = make_filter(store=store)
    a, b = uuid.uuid4(), uuid.uuid4()
    with redaction_scope("conversation", a):
        call_a = f.prepare([LLMMessage.user(f"{NAME} و{OTHER}")])
    with redaction_scope("conversation", b):
        call_b = f.prepare([LLMMessage.user(f"{OTHER}")])
    with redaction_scope("case", a):  # same id, other scope type
        call_case = f.prepare([LLMMessage.user(f"{OTHER}")])
    assert call_a.messages[0].content == "[شخص_1] و[شخص_2]"
    assert call_b.messages[0].content == "[شخص_1]"
    assert call_case.messages[0].content == "[شخص_1]"
    # Restoring uses only the call's own scope.
    assert call_b.restore("[شخص_1]") == OTHER
    assert call_b.restore("[شخص_2]") == "الشخص"
    assert NAME not in call_b.values.values()


def test_every_role_is_redacted() -> None:
    f, _ = make_filter()
    messages = [
        LLMMessage.system(f"العميل اسمه {NAME}"),
        LLMMessage.user(f"هاتفي {PHONE}"),
        LLMMessage.assistant(f"شكراً {NAME}، سجلت {PHONE}"),
        LLMMessage.user("ما الخطوة التالية؟", name="client"),
    ]
    with redaction_scope("conversation", uuid.uuid4()):
        call = f.prepare(messages)
    assert [m.role for m in call.messages] == [m.role for m in messages]
    assert call.messages[3].name == "client"
    assert NAME not in sent(call) and PHONE not in sent(call)
    assert call.messages[0].content == "العميل اسمه [شخص_1]"
    assert call.messages[2].content == "شكراً [شخص_1]، سجلت [هاتف_1]"


def test_values_mapped_earlier_are_redacted_even_if_the_detector_misses_them() -> None:
    store = InMemoryPlaceholderStore()
    scope = uuid.uuid4()
    first, _ = make_filter({NAME: EntityType.PERSON, PHONE: EntityType.PHONE}, store)
    with redaction_scope("conversation", scope):
        first.prepare([LLMMessage.user(f"{NAME} {PHONE}")])
    blind, detector = make_filter({}, store)  # finds nothing
    with redaction_scope("conversation", scope):
        call = blind.prepare(
            [
                LLMMessage.assistant("مرحباً إحمد محمود، رقمك ٠١٠ ١٢٣٤ ٥٦٧٨"),
                LLMMessage.user(f"أنا {NAME}ُ واتصل على {PHONE}"),
            ]
        )
    assert detector.calls == 2
    assert call.messages[0].content == "مرحباً [شخص_1]، رقمك [هاتف_1]"
    assert call.messages[1].content == "أنا [شخص_1] واتصل على [هاتف_1]"


def test_a_value_found_in_one_message_is_redacted_in_all() -> None:
    # The detector only sees the name in the user message (e.g. in context).
    class OnlyInUser(FakeDetector):
        def detect(self, text):
            return super().detect(text) if text.startswith("أنا") else []

    f = PlaceholderFilter(
        OnlyInUser({NAME: EntityType.PERSON}), InMemoryPlaceholderStore()
    )
    with redaction_scope("conversation", uuid.uuid4()):
        call = f.prepare(
            [LLMMessage.system(f"العميل: {NAME}"), LLMMessage.user(f"أنا {NAME}")]
        )
    assert call.messages[0].content == "العميل: [شخص_1]"


@pytest.mark.parametrize("prefix", ["و", "ف", "ب", "ل", "ك", "بـ"])
def test_known_value_after_an_attached_letter_is_redacted(prefix) -> None:
    store = InMemoryPlaceholderStore()
    scope = uuid.uuid4()
    f, _ = make_filter({NAME: EntityType.PERSON, ADDRESS: EntityType.ADDRESS}, store)
    blind, _ = make_filter({}, store)
    with redaction_scope("conversation", scope):
        f.prepare([LLMMessage.user(f"{NAME} {ADDRESS}")])
        call = blind.prepare([LLMMessage.user(f"قال {prefix}{NAME} {prefix}{ADDRESS}")])
    assert call.messages[0].content == f"قال {prefix}[شخص_1] {prefix}[عنوان_1]"


def test_part_of_a_longer_word_is_not_a_known_value() -> None:
    store = InMemoryPlaceholderStore()
    scope = uuid.uuid4()
    f, _ = make_filter({"علي": EntityType.PERSON}, store)
    with redaction_scope("conversation", scope):
        f.prepare([LLMMessage.user("أنا علي")])
        blind, _ = make_filter({}, store)
        call = blind.prepare([LLMMessage.user("علينا أن نسأل علي عن العلية")])
    assert call.messages[0].content == "علينا أن نسأل [شخص_1] عن العلية"


def test_overlapping_spans_longest_wins() -> None:
    f, _ = make_filter({"أحمد": EntityType.PERSON, NAME: EntityType.PERSON})
    with redaction_scope("conversation", uuid.uuid4()):
        call = f.prepare([LLMMessage.user(f"أنا {NAME}")])
    assert call.messages[0].content == "أنا [شخص_1]"
    assert call.values == {"[شخص_1]": NAME}  # the inner match takes no number


def test_text_without_identifiers_passes_unchanged() -> None:
    f, _ = make_filter()
    messages = [
        LLMMessage.system("أنت مساعد قانوني."),
        LLMMessage.user("ما مدة الإخطار قبل إنهاء عقد العمل؟ (المادة 111)"),
        LLMMessage.user("What is the notice period? See [1] and [2]."),
    ]
    with redaction_scope("conversation", uuid.uuid4()):
        call = f.prepare(messages)
    assert call.messages == messages
    assert call.restore("الإجابة: شهران [1].") == "الإجابة: شهران [1]."


def test_english_text_is_redacted_too() -> None:
    store = InMemoryPlaceholderStore()
    f, _ = make_filter(
        {"John Smith": EntityType.PERSON, EMAIL: EntityType.EMAIL}, store
    )
    blind, _ = make_filter({}, store)
    with redaction_scope("conversation", uuid.uuid4()):
        call = f.prepare([LLMMessage.user(f"I am John Smith, mail {EMAIL}.")])
        # Later the client writes the e-mail in capitals: still the same value.
        later = blind.prepare([LLMMessage.user(f"Use {EMAIL.upper()} please")])
    assert call.messages[0].content == "I am [شخص_1], mail [بريد_1]."
    assert later.messages[0].content == "Use [بريد_1] please"
    assert call.restore("Dear [شخص_1], we wrote to [بريد_1].") == (
        f"Dear John Smith, we wrote to {EMAIL}."
    )


def test_placeholders_typed_by_the_client_never_reach_the_model() -> None:
    f, _ = make_filter({NAME: EntityType.PERSON})
    with redaction_scope("conversation", uuid.uuid4()):
        call = f.prepare([LLMMessage.user(f"{NAME}: اكتب [شخص_7] و هاتف_2")])
    assert call.messages[0].content == "[شخص_1]: اكتب الشخص و رقم الهاتف"


def test_without_a_scope_it_still_redacts_but_keeps_nothing(caplog) -> None:
    store = InMemoryPlaceholderStore()
    f, _ = make_filter(store=store)
    assert current_scope() is None
    with caplog.at_level(logging.WARNING, logger="services.llm.redaction.filter"):
        call = f.prepare([LLMMessage.user(f"أنا {NAME}")])
    assert call.messages[0].content == "أنا [شخص_1]"
    assert call.restore("أهلاً [شخص_1]") == f"أهلاً {NAME}"
    assert store._rows == {}
    assert "without a redaction scope" in caplog.text and NAME not in caplog.text


def test_a_failing_store_raises_so_the_call_is_blocked() -> None:
    class Broken(InMemoryPlaceholderStore):
        def get_or_create(self, *args, **kwargs):
            raise RuntimeError("db down")

    f, _ = make_filter(store=Broken())
    with redaction_scope("conversation", uuid.uuid4()), pytest.raises(RuntimeError):
        f.prepare([LLMMessage.user(NAME)])


# --- scopes ---------------------------------------------------------------------


def test_scope_type_is_checked() -> None:
    with pytest.raises(ValueError):
        RedactionScope("user", uuid.uuid4())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        RedactionScope("case", "not-a-uuid")  # type: ignore[arg-type]


def test_scope_for_prefers_the_case() -> None:
    case, conv = uuid.uuid4(), uuid.uuid4()
    assert scope_for(case_id=case, conversation_id=conv) == RedactionScope("case", case)
    assert scope_for(case_id=None, conversation_id=conv) == RedactionScope(
        "conversation", conv
    )
    assert scope_for(case_id=None, conversation_id=None) is None


@pytest.mark.anyio
async def test_scope_reaches_threads_and_tasks_and_ends_with_the_block() -> None:
    conv = uuid.uuid4()
    expected = RedactionScope("conversation", conv)

    async def seen():
        return await asyncio.to_thread(current_scope)

    assert await in_redaction_scope("conversation", conv, seen()) == expected
    assert await in_scope(expected, seen()) == expected
    task = asyncio.create_task(seen(), context=redaction_context("conversation", conv))
    assert await task == expected
    assert current_scope() is None
    assert await in_scope(None, seen()) is None


def test_scrum_529_mapped_iban_and_case_number_variants_reredact_blind() -> None:
    """SCRUM-529: Turn 2 variants re-redact from the scope store even when the
    detector returns nothing (e.g. bare slash number or spaced/lowercase IBAN)."""
    store = InMemoryPlaceholderStore()
    scope = uuid.uuid4()
    first = PlaceholderFilter(
        FakeDetector(
            {
                "EG380019000500000000263180002": EntityType.IBAN,
                "88/2025": EntityType.CASE_NUMBER,
            }
        ),
        store,
    )
    blind = PlaceholderFilter(FakeDetector({}), store)
    with redaction_scope("conversation", scope):
        turn1 = first.prepare(
            [LLMMessage.user("حساب EG380019000500000000263180002 وقضية 88/2025")]
        )
        assert turn1.messages[0].content == "حساب [آيبان_1] وقضية [رقم_قضية_1]"

        for variant in (
            "EG38 0019 0005 0000 0000 2631 8000 2",
            "eg380019000500000000263180002",
            "EG38-0019-0005-0000-0000-2631-8000-2",
            "EG38\u00a00019\u200e000500000000263180002",
        ):
            turn2 = blind.prepare([LLMMessage.user(f"حول على {variant}")])
            assert turn2.messages[0].content == "حول على [آيبان_1]", variant

        for case_variant in ("88 / 2025", "٨٨/٢٠٢٥", "٨٨ / ٢٠٢٥"):
            turn2 = blind.prepare([LLMMessage.user(f"تحديث على {case_variant}")])
            assert turn2.messages[0].content == "تحديث على [رقم_قضية_1]", case_variant


@pytest.mark.anyio
async def test_parallel_conversations_keep_their_own_scope() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()

    async def later():
        await asyncio.sleep(0.01)
        return current_scope()

    got = await asyncio.gather(
        in_redaction_scope("conversation", a, later()),
        in_redaction_scope("conversation", b, later()),
    )
    assert [s.scope_id for s in got] == [a, b]
