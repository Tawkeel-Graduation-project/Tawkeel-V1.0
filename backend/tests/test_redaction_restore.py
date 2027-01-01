"""Real values back in model replies, whole and streamed (SCRUM-533)."""

import json
import logging
import re
import uuid

import pytest
from redaction_fakes import FakeDetector
from services.llm.models import LLMMessage
from services.llm.redaction import (
    EntityType,
    InMemoryPlaceholderStore,
    PlaceholderFilter,
    redaction_scope,
)

NAME = "أحمد محمود"
OTHER = "منى علي"
PHONE = "01012345678"
NID = "29801011234567"
# Values JSON cannot hold as-is: a quote, a backslash, a newline.
QUOTED = 'أحمد "الصغير" محمود'
BACKSLASH = "شركة النور\\مصر"
MULTILINE = "15 شارع النصر\nالدور الثالث"

VALUES = {
    NAME: EntityType.PERSON,
    OTHER: EntityType.PERSON,
    PHONE: EntityType.PHONE,
    NID: EntityType.NATIONAL_ID,
    QUOTED: EntityType.PERSON,
    BACKSLASH: EntityType.PERSON,
    MULTILINE: EntityType.ADDRESS,
}

# Anything that would still show a placeholder (or a piece of one).
LEFTOVER = re.compile(
    r"[\[［【]\s*(شخص|هاتف|رقم[ _]*قومي|رقم[ _]*قض[يةه]|بريد|عنوان|[اأإآ]يبان)"
    r"|(شخص|هاتف|بريد|عنوان|[اأإآ]يبان|رقم[ _]*قض[يةه])_\d"
)


def call_for(text: str):
    """A call whose mapping is: NAME [شخص_1], OTHER [شخص_2], PHONE [هاتف_1],
    NID [رقم_قومي_1], then whatever else ``text`` holds."""
    f = PlaceholderFilter(FakeDetector(VALUES), InMemoryPlaceholderStore())
    with redaction_scope("conversation", uuid.uuid4()):
        return f.prepare([LLMMessage.user(f"{NAME} {OTHER} {PHONE} {NID} {text}")])


@pytest.fixture
def call():
    c = call_for(f"{QUOTED} {BACKSLASH} {MULTILINE}")
    assert c.values == {
        "[شخص_1]": NAME,
        "[شخص_2]": OTHER,
        "[هاتف_1]": PHONE,
        "[رقم_قومي_1]": NID,
        "[شخص_3]": QUOTED,
        "[شخص_4]": BACKSLASH,
        "[عنوان_1]": MULTILINE,
    }
    return c


def every_split(text: str):
    """The text cut into two pieces at every position, and into single chars."""
    for k in range(len(text) + 1):
        yield [text[:k], text[k:]]
    yield list(text)
    yield ["", text, ""]


# --- whole replies -----------------------------------------------------------


def test_restore_whole_text(call) -> None:
    reply = "السيد [شخص_1] اتصل بـ [شخص_2] على [هاتف_1]، رقمه القومي [رقم_قومي_1]."
    assert call.restore(reply) == (
        f"السيد {NAME} اتصل بـ {OTHER} على {PHONE}، رقمه القومي {NID}."
    )


@pytest.mark.parametrize(
    "written",
    [
        "[شخص_1]",
        "[ شخص_1 ]",
        "[شخص _ 1]",
        "[شخص 1]",
        "[شخص_١]",  # Arabic-Indic digit
        "[شخص_۱]",  # Persian digit
        "［شخص_1］",  # fullwidth brackets
        "【شخص_1】",
        "[شخص_1",  # missing closing bracket
        "شخص_1]",  # missing opening bracket
        "شخص_1",  # no brackets, but clearly label_N
        "[شخص_01]",
    ],
)
def test_small_model_changes_are_tolerated(call, written) -> None:
    assert call.restore(f"مرحباً {written} كيف حالك") == f"مرحباً {NAME} كيف حالك"


@pytest.mark.parametrize("prefix", ["و", "ف", "ب", "ل", "ك", "بـ"])
def test_attached_letter_before_a_bare_placeholder(call, prefix) -> None:
    assert call.restore(f"قال {prefix}شخص_1 ذلك") == f"قال {prefix}{NAME} ذلك"
    for pieces in every_split(f"{prefix}شخص_2"):
        assert "".join(call.restore_stream(iter(pieces))) == f"{prefix}{OTHER}"


def test_bare_label_inside_a_word_is_left_alone(call) -> None:
    for text in ("مشخص_1", "الشخص_1x", "ووشخص_1"):
        assert call.restore(text) == text


@pytest.mark.parametrize(
    "written", ["[رقم_قومي_1]", "[رقم قومي_1]", "[رقم_قومي 1]", "[رقمقومي_1]"]
)
def test_two_word_label_variants(call, written) -> None:
    assert call.restore(f"الرقم: {written}") == f"الرقم: {NID}"


@pytest.mark.parametrize(
    ("invented", "neutral"),
    [
        ("[شخص_9]", "الشخص"),
        ("[هاتف_2]", "رقم الهاتف"),
        ("[رقم_قومي_5]", "الرقم القومي"),
        ("[بريد_1]", "البريد الإلكتروني"),
        ("[عنوان_7]", "العنوان"),
        ("شخص_12", "الشخص"),
    ],
)
def test_unknown_placeholders_become_a_neutral_word(
    call, invented, neutral, caplog
) -> None:
    with caplog.at_level(logging.WARNING, logger="services.llm.redaction.filter"):
        out = call.restore(f"تواصل مع {invented} اليوم")
    assert out == f"تواصل مع {neutral} اليوم"
    assert not LEFTOVER.search(out)
    assert "unknown placeholder" in caplog.text
    for value in call.values.values():
        assert value not in caplog.text


def test_placeholder_from_another_conversation_is_not_restored() -> None:
    mine = call_for("")  # NAME is [شخص_1] here
    f = PlaceholderFilter(
        FakeDetector({"سارة": EntityType.PERSON}), InMemoryPlaceholderStore()
    )
    with redaction_scope("conversation", uuid.uuid4()):
        theirs = f.prepare([LLMMessage.user("سارة")])
    assert theirs.restore("[شخص_1] و[شخص_2]") == "سارة والشخص"
    assert NAME not in theirs.restore("[شخص_1]")
    assert mine.restore("[شخص_1]") == NAME


@pytest.mark.parametrize(
    "text",
    [
        "",
        "لا توجد أسماء هنا. المادة 111 تنص على شهرين.",
        "قائمة: [1] أولاً، [2] ثانياً، [ملاحظة] مهمة",
        "كل شخص له الحق، وهاتف المكتب متاح، والعنوان معروف.",
        "شخصية بارزة، شخص1 ليس تسمية",
        "Plain English text with [brackets] and an_underscore_1.",
        '{"status": "answered", "claims": '
        '[{"text": "نعم \\"هكذا\\"", "source_ids": ["S1"]}]}',
    ],
)
def test_text_without_placeholders_passes_unchanged(call, text) -> None:
    assert call.restore(text) == text
    for pieces in every_split(text):
        assert "".join(call.restore_stream(iter(pieces))) == text


def test_english_reply(call) -> None:
    assert call.restore("Dear [شخص_1], call [هاتف_1].") == f"Dear {NAME}, call {PHONE}."


# --- streamed replies --------------------------------------------------------

STREAMED = [
    "السيد [شخص_1] اتصل بـ [شخص_2] على [هاتف_1].",
    "[شخص_1]",
    "[ شخص _ ١ ] و【رقم قومي_1】 وشخص_2 و[شخص_9]",
    "نهاية [شخص_1",
    "Dear [شخص_2], bye",
]


@pytest.mark.parametrize("text", STREAMED)
def test_restore_stream_with_placeholders_split_everywhere(call, text) -> None:
    expected = call.restore(text)
    assert not LEFTOVER.search(expected)
    for pieces in every_split(text):
        out = list(call.restore_stream(iter(pieces)))
        assert "".join(out) == expected, pieces
        for piece in out:  # no piece ever shows a placeholder or a part of one
            assert not LEFTOVER.search(piece), (pieces, piece)
            assert "[شخ" not in piece and "[هات" not in piece


def test_stream_holds_back_only_what_it_must(call) -> None:
    pieces = iter(["مرحباً ", "[شخ", "ص_1]", " كيف ", "حالك"])
    out = call.restore_stream(pieces)
    assert next(out) == "مرحباً "
    assert next(out) == NAME
    assert next(out) == " كيف "
    assert next(out) == "حالك"
    assert list(out) == []


def test_stream_releases_brackets_that_are_not_placeholders(call) -> None:
    out = list(call.restore_stream(iter(["انظر [", "1] و[ملا", "حظة]"])))
    assert "".join(out) == "انظر [1] و[ملاحظة]"


def test_stream_gives_everything_at_the_end(call) -> None:
    assert "".join(call.restore_stream(iter(["القيمة [شخص_", "1"]))) == f"القيمة {NAME}"
    assert "".join(call.restore_stream(iter(["حرف [", ""]))) == "حرف ["


def test_stream_with_no_pieces(call) -> None:
    assert list(call.restore_stream(iter([]))) == []


# --- JSON replies (structured output) ----------------------------------------


def _json_reply(*claims: str) -> str:
    # How a model writes it: placeholders inside JSON strings, kept as-is.
    body = ", ".join(f'{{"text": "{c}", "source_ids": ["S1"]}}' for c in claims)
    return f'{{"status": "answered", "claims": [{body}]}}'


@pytest.mark.parametrize(
    ("placeholder", "value"),
    [("[شخص_3]", QUOTED), ("[شخص_4]", BACKSLASH), ("[عنوان_1]", MULTILINE)],
)
def test_json_reply_parses_to_the_exact_value(call, placeholder, value) -> None:
    raw = _json_reply(f"الموكل {placeholder} محق", f"{placeholder}")
    restored = call.restore(raw)
    parsed = json.loads(restored)
    assert parsed["claims"][0]["text"] == f"الموكل {value} محق"
    assert parsed["claims"][1]["text"] == value
    for pieces in every_split(raw):
        assert "".join(call.restore_stream(iter(pieces))) == restored, pieces


PARTIES = f"{QUOTED} ضد {BACKSLASH}"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            '```json\n{"fields": {"parties": "[شخص_3] ضد [شخص_4]"}}\n```',
            {"fields": {"parties": PARTIES}},
        ),
        (
            '  \n{"fields": {"parties": "[شخص_3] ضد [شخص_4]"}}',
            {"fields": {"parties": PARTIES}},
        ),
        ('[{"a": "[شخص_3]"}, {"a": "[شخص_4]"}]', [{"a": QUOTED}, {"a": BACKSLASH}]),
    ],
)
def test_fenced_and_array_json_is_escaped_too(call, raw, expected) -> None:
    restored = call.restore(raw)
    inner = restored.strip().removeprefix("```json").removesuffix("```")
    assert json.loads(inner) == expected
    for pieces in every_split(raw):
        assert "".join(call.restore_stream(iter(pieces))) == restored


def test_json_escaping_follows_the_string_state(call) -> None:
    # An escaped quote inside a string does not end it; keys are strings too.
    raw = '{"note": "قال \\"[شخص_3]\\" ثم", "[شخص_4]": 1}'
    parsed = json.loads(call.restore(raw))
    assert parsed == {"note": f'قال "{QUOTED}" ثم', BACKSLASH: 1}


def test_plain_text_reply_is_not_escaped(call) -> None:
    raw = 'قال [شخص_3] "اتفقنا" و[شخص_4]\n[عنوان_1]'
    assert call.restore(raw) == f'قال {QUOTED} "اتفقنا" و{BACKSLASH}\n{MULTILINE}'
    # A reply starting with a placeholder is text, not a JSON array.
    assert call.restore('[شخص_3] قال "نعم"') == f'{QUOTED} قال "نعم"'


def test_unknown_placeholder_inside_json_stays_valid_json(call) -> None:
    parsed = json.loads(call.restore('{"text": "[شخص_77] و[هاتف_9]"}'))
    assert parsed == {"text": "الشخص ورقم الهاتف"}


def test_restored_json_sent_back_is_redacted_again() -> None:
    """generate_structured's repair prompt quotes the restored reply: the
    escaped values must still be recognised and never leave."""
    store = InMemoryPlaceholderStore()
    scope = uuid.uuid4()
    first = PlaceholderFilter(FakeDetector(VALUES), store)
    blind = PlaceholderFilter(FakeDetector({}), store)  # the detector misses them
    with redaction_scope("conversation", scope):
        call = first.prepare([LLMMessage.user(f"{QUOTED} {BACKSLASH} {MULTILINE}")])
        restored = call.restore(_json_reply("[شخص_1]", "[شخص_2]", "[عنوان_1]"))
        again = blind.prepare([LLMMessage.assistant(restored)])
    sent = again.messages[0].content
    for value in (QUOTED, BACKSLASH, MULTILINE, "الصغير", "النور", "الدور"):
        assert value not in sent
    claims = json.loads(sent)["claims"]
    assert [c["text"] for c in claims] == ["[شخص_1]", "[شخص_2]", "[عنوان_1]"]


def test_scrum_529_case_number_and_iban_restore_variants_streaming_and_defuse() -> None:
    """SCRUM-529: [رقم_قضية_1] / [آيبان_1] and Arabic orthographic variants
    ([رقم_قضيه_1], [ايبان_1], [أيبان_1]) restore, stream, defuse, and fall back
    to neutral words without leaking raw placeholders."""
    case_val = "٢٣٤٥ لسنة ٢٠٢٥"
    iban_val = "EG380019000500000000263180002"
    mapping = {
        case_val: EntityType.CASE_NUMBER,
        iban_val: EntityType.IBAN,
    }
    f = PlaceholderFilter(FakeDetector(mapping), InMemoryPlaceholderStore())
    with redaction_scope("conversation", uuid.uuid4()):
        prepared = f.prepare([LLMMessage.user(f"الدعوى {case_val} والحساب {iban_val}")])
        assert prepared.messages[0].content == "الدعوى [رقم_قضية_1] والحساب [آيبان_1]"

        # Canonical + orthographic variants + bare label_N + unknown neutral fallback.
        for reply, expected in [
            (
                "بخصوص [رقم_قضية_1] والحساب [آيبان_1].",
                f"بخصوص {case_val} والحساب {iban_val}.",
            ),
            (
                "بخصوص [رقم_قضيه_1] و[ايبان_1] و[أيبان_1].",
                f"بخصوص {case_val} و{iban_val} و{iban_val}.",
            ),
            (
                "ملف رقم_قضيه_1 وحساب ايبان_1.",
                f"ملف {case_val} وحساب {iban_val}.",
            ),
            (
                "انظر [رقم_قضيه_9] و[ايبان_9].",
                "انظر رقم القضية ورقم الآيبان.",
            ),
        ]:
            restored = prepared.restore(reply)
            assert restored == expected
            assert not LEFTOVER.search(restored)
            for pieces in every_split(reply):
                assert "".join(prepared.restore_stream(iter(pieces))) == expected

        # PR #598 #77: space-only CASE_NUMBER prose is neither defused nor restored.
        assert prepared.restore("ملخص [رقم قضيه 1] وفيه") == "ملخص [رقم قضيه 1] وفيه"

        # Client-typed orthographic variants are defused before sending.
        defused = f.prepare([LLMMessage.user("لا تكشف [ايبان_1] ولا [رقم_قضيه_1]")])
        assert "[ايبان_1]" not in defused.messages[0].content
        assert "[رقم_قضيه_1]" not in defused.messages[0].content
        assert "رقم الآيبان" in defused.messages[0].content
        assert "رقم القضية" in defused.messages[0].content


def test_pr598_restore_stream_with_invisible_marks(call) -> None:
    """PR #598 #78: restore_stream holds back placeholders split around bidi marks."""
    for pieces in (
        ["[شخص_\u200f", "1]"],
        ["[\u200f", "شخص_1]"],
        ["[شخص_\u202e", "1]"],
        ["[\u2060", "شخص_1]"],
        ["[", "\u200fشخص_", "\u200f1]"],
    ):
        assert "".join(call.restore_stream(iter(pieces))) == "أحمد محمود", pieces
