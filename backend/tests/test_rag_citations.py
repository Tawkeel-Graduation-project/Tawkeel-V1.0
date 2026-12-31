"""Tests for source labelling, citation attachment, and unsupported-claim marking."""

import json
import uuid
from datetime import date
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from services.llm import LLMMessage, MockLLMProvider, generate_structured
from services.rag import (
    EXCERPT_MAX_CHARS,
    MAX_SOURCES,
    MIN_ARABIC_LETTER_RATIO,
    AnswerStatus,
    Claim,
    GroundedAnswer,
    LegalAnswer,
    SourceChunk,
    SourceContext,
    SourceType,
    UnsupportedReason,
    ground_answer,
    language_problem,
    make_excerpt,
    make_source_validator,
    mentioned_articles,
)

LAW = "Egyptian Labor Law 12-2003"


def _chunk(article: str | None, text: str | None = None, **overrides) -> SourceChunk:
    fields = {
        "chunk_id": uuid.uuid4(),
        "source_type": "law",
        "source_name": LAW,
        "article_number": article,
        "text": text or f"نص المادة {article}.",
    }
    fields.update(overrides)
    return SourceChunk(**fields)


@pytest.fixture
def context() -> SourceContext:
    """S1 = article 111, S2 = article 112, S3 = a ruling with no article number."""
    return SourceContext.from_chunks(
        [
            _chunk("111"),
            _chunk("112"),
            _chunk(None, source_type="ruling", source_name="نقض 1234 لسنة 80"),
        ]
    )


def _answer(*claims: tuple[str, list[str]]) -> LegalAnswer:
    return LegalAnswer(
        status=AnswerStatus.ANSWERED,
        claims=[Claim(text=text, source_ids=ids) for text, ids in claims],
    )


# --- SourceContext: labelling, dedupe, adapters ---------------------------------


def test_from_chunks_labels_in_retrieval_order_and_dedupes() -> None:
    first, second, third = _chunk("1"), _chunk("2"), _chunk("3")

    context = SourceContext.from_chunks([first, second, first, third, second])

    assert context.labels == ("S1", "S2", "S3")
    assert [context.get(label) for label in context.labels] == [first, second, third]
    assert "S2" in context and "S4" not in context and 42 not in context
    assert context.get("S9") is None and len(context) == 3


def test_from_chunks_keeps_only_the_top_ranked_sources() -> None:
    chunks = [_chunk(str(i)) for i in range(MAX_SOURCES + 5)]

    context = SourceContext.from_chunks(chunks)
    assert len(context) == MAX_SOURCES
    assert context.get(f"S{MAX_SOURCES}") == chunks[MAX_SOURCES - 1]

    assert len(SourceContext.from_chunks(chunks, max_sources=2)) == 2
    with pytest.raises(ValueError):
        SourceContext.from_chunks(chunks, max_sources=0)


def test_from_chunks_accepts_orm_rows_and_search_results() -> None:
    row = SimpleNamespace(
        id=uuid.uuid4(),
        source_type="law",
        source_name=LAW,
        article_number="69",
        source_date=date(2003, 4, 7),
        url="https://example.test/69",
        text="لا يجوز فصل العامل إلا إذا ارتكب خطأ جسيماً.",
    )

    context = SourceContext.from_chunks([(row, 0.12), row])

    chunk = context.get("S1")
    assert len(context) == 1
    assert chunk.chunk_id == row.id and chunk.source_type == SourceType.LAW
    assert chunk.article_number == "69" and chunk.source_date == date(2003, 4, 7)
    assert SourceChunk.from_legal_chunk(row) == chunk


def test_source_chunk_rejects_unknown_source_type() -> None:
    with pytest.raises(ValidationError):
        _chunk("1", source_type="legislation")


def test_empty_context() -> None:
    context = SourceContext.from_chunks([])

    assert context.labels == () and len(context) == 0


# --- make_source_validator ------------------------------------------------------


def test_validator_accepts_known_labels(context: SourceContext) -> None:
    validate = make_source_validator(context)

    assert validate(_answer(("نص", ["S1", "S3"]), ("نص آخر", ["S2"]))) == []


def test_validator_reports_unknown_ids_without_echoing_them(
    context: SourceContext,
) -> None:
    errors = make_source_validator(context)(_answer(("نص", ["S1", "S9", "UUID-X"])))

    assert errors == [
        "claims.0.source_ids.1: unknown source id; use only: S1, S2, S3",
        "claims.0.source_ids.2: unknown source id; use only: S1, S2, S3",
    ]


def test_validator_reports_duplicate_ids_within_a_claim(
    context: SourceContext,
) -> None:
    errors = make_source_validator(context)(_answer(("نص", ["S1", "S2", "S1"])))

    assert errors == ["claims.0.source_ids.2: duplicate source id in this claim"]


def test_validator_allows_same_id_across_claims(context: SourceContext) -> None:
    answer = _answer(("أ", ["S1"]), ("ب", ["S1"]))

    assert make_source_validator(context)(answer) == []


@pytest.mark.parametrize(
    "claims",
    [[("نص", [])], [("نص", []), ("نص آخر", [])], [("نص", ["S9"])]],
    ids=["one_uncited", "all_uncited", "only_unknown"],
)
def test_validator_rejects_answered_without_any_known_citation(
    context: SourceContext, claims
) -> None:
    errors = make_source_validator(context)(_answer(*claims))

    assert any("must cite at least one source" in e for e in errors)


def test_validator_does_not_reject_a_single_uncited_claim(
    context: SourceContext,
) -> None:
    answer = _answer(("نص مدعوم", ["S1"]), ("نص بلا مصدر", []))

    assert make_source_validator(context)(answer) == []


@pytest.mark.parametrize(
    "answer",
    [
        LegalAnswer(status=AnswerStatus.NO_SOURCE),
        LegalAnswer(
            status=AnswerStatus.NEEDS_CLARIFICATION,
            clarification_question="هل العقد محدد المدة؟",
        ),
    ],
    ids=["no_source", "needs_clarification"],
)
def test_validator_accepts_non_answered_statuses(answer: LegalAnswer) -> None:
    assert make_source_validator(SourceContext.from_chunks([]))(answer) == []


# --- Article mentions -----------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("وفقاً للمادة 111 والمادة ١١٢", {"111", "112"}),
        ("المادةُ (٦٩) من القانون", {"69"}),
        ("مادة رقم 47", {"47"}),
        ("ماده 069", {"69"}),
        ("بالمادة۱۲", {"12"}),
        ("وجود العامل تحت تأثير مادة مخدرة", set()),
        ("لا يذكر رقم مادة", set()),
    ],
)
def test_mentioned_articles(text: str, expected: set[str]) -> None:
    assert mentioned_articles(text) == expected


# --- ground_answer --------------------------------------------------------------


def test_supported_claims_get_citations(context: SourceContext) -> None:
    grounded = ground_answer(
        _answer(("يجب الإخطار قبل الإنهاء بشهرين وفقاً للمادة 111.", ["S1"])), context
    )

    assert grounded.status == AnswerStatus.ANSWERED
    assert grounded.has_unsupported_claims is False
    claim = grounded.claims[0]
    assert claim.supported and claim.unsupported_reason is None
    citation = grounded.citations[0]
    assert citation.label == "S1" and citation.article_number == "111"
    assert citation.chunk_id == context.get("S1").chunk_id
    assert citation.source_type == SourceType.LAW and citation.source_name == LAW
    assert citation.excerpt == "نص المادة 111."


def test_claim_with_empty_source_ids_is_marked(context: SourceContext) -> None:
    grounded = ground_answer(
        _answer(("حكم مدعوم.", ["S1"]), ("حكم بلا مصدر.", [])), context
    )

    assert grounded.status == AnswerStatus.ANSWERED
    assert grounded.has_unsupported_claims is True
    marked = grounded.claims[1]
    assert marked.text == "حكم بلا مصدر." and not marked.supported
    assert marked.unsupported_reason == UnsupportedReason.NO_SOURCE_CITED
    assert [c.label for c in grounded.citations] == ["S1"]


def test_claim_with_only_unknown_ids_is_marked(context: SourceContext) -> None:
    grounded = ground_answer(_answer(("أ", ["S1"]), ("ب", ["S9"])), context)

    marked = grounded.claims[1]
    assert marked.source_ids == []
    assert marked.unsupported_reason == UnsupportedReason.NO_SOURCE_CITED


@pytest.mark.parametrize(
    "text",
    ["طبقاً للمادة 69 يجوز الفصل.", "طبقاً للمادة ٦٩ يجوز الفصل."],
    ids=["western_digits", "arabic_indic_digits"],
)
def test_article_mismatch_is_marked(context: SourceContext, text: str) -> None:
    grounded = ground_answer(_answer(("أ", ["S2"]), (text, ["S1"])), context)

    mismatched = grounded.claims[1]
    assert not mismatched.supported
    assert mismatched.unsupported_reason == UnsupportedReason.ARTICLE_MISMATCH
    assert mismatched.source_ids == ["S1"]
    assert [c.label for c in grounded.citations] == ["S2"]


@pytest.mark.parametrize(
    "text",
    ["مهلة الإخطار شهران (المادة 111).", "مهلة الإخطار شهران (المادة ١١١)."],
    ids=["western_digits", "arabic_indic_digits"],
)
def test_article_match_with_either_digit_style(
    context: SourceContext, text: str
) -> None:
    grounded = ground_answer(_answer((text, ["S1"])), context)

    assert grounded.claims[0].supported


def test_source_article_number_digits_are_normalized() -> None:
    context = SourceContext.from_chunks([_chunk("٤٧")])

    grounded = ground_answer(_answer(("وفقاً للمادة 47.", ["S1"])), context)

    assert grounded.claims[0].supported


@pytest.mark.parametrize(
    ("text", "supported"),
    [
        ("وفقاً للمادة 18 مكررا ثالثا.", True),
        ("وفقاً للمادة ١٨ مكرراً ثالثاً.", True),
        ("وفقاً للمادة (18) مكرر ثالثا.", True),
        ("وفقاً للمادة 18.", False),
        ("وفقاً للمادة 18 مكررا.", False),
        ("وفقاً للمادة 18 مكررا ثانيا.", False),
    ],
)
def test_bis_articles_are_told_apart(text: str, supported: bool) -> None:
    context = SourceContext.from_chunks([_chunk("18 مكررا ثالثا")])

    claim = ground_answer(_answer(("أ", ["S1"]), (text, ["S1"])), context).claims[1]

    assert claim.supported is supported


@pytest.mark.parametrize(
    ("text", "supported"),
    [
        ("لا نقض طبقاً للمادة 14 من القانون رقم 10 لسنة 2004.", True),
        ("لا نقض طبقاً للمادة (١٤) من قانون محاكم الأسرة رقم ١٠ لسنة ٢٠٠٤.", True),
        ("لا نقض طبقاً للمادة 14.", False),
        ("لا نقض طبقاً للمادة 14 من القانون رقم 1 لسنة 2000.", False),
        ("لا نقض طبقاً للمادة 15 من القانون رقم 10 لسنة 2004.", False),
        ("يراجع المادة 250 من قانون المرافعات.", False),
        ("المادة 14 من اللائحة التنفيذية للقانون رقم 10 لسنة 2004.", False),
        ("المادة 14 من لائحة القانون رقم 10 لسنة 2004.", False),
        ("المادة 14 من قرار وزير العدل بالقانون رقم 10 لسنة 2004.", False),
        ("المادة 14 من القانون ولائحته التنفيذية رقم 10 لسنة 2004.", False),
    ],
)
def test_another_laws_article_needs_its_law(text: str, supported: bool) -> None:
    """An article that the cited text itself points to, as in a note."""
    source = _chunk("62").model_copy(
        update={
            "text": "مواعيد النقض. (ملاحظة: لا نقض، مع مراعاة المادة 250 من قانون "
            "المرافعات. المصدر: المادة 14 من القانون رقم 10 لسنة 2004، الجريدة)"
        }
    )
    context = SourceContext.from_chunks([source])

    claim = ground_answer(_answer(("أ", ["S1"]), (text, ["S1"])), context).claims[1]

    assert claim.supported is supported


def test_multiple_sources_one_matching_article_is_supported(
    context: SourceContext,
) -> None:
    grounded = ground_answer(_answer(("وفقاً للمادة 112.", ["S1", "S2"])), context)

    assert grounded.claims[0].supported
    assert [c.label for c in grounded.citations] == ["S1", "S2"]


def test_article_mentioned_but_only_ruling_cited_is_mismatch(
    context: SourceContext,
) -> None:
    grounded = ground_answer(
        _answer(("أ", ["S1"]), ("قضت المحكمة بتطبيق المادة 111.", ["S3"])), context
    )

    assert grounded.claims[1].unsupported_reason == UnsupportedReason.ARTICLE_MISMATCH


def test_citations_deduped_in_first_cited_order(context: SourceContext) -> None:
    grounded = ground_answer(
        _answer(("أ", ["S3", "S1"]), ("ب", ["S1", "S2"]), ("ج", ["S3"])), context
    )

    assert [c.label for c in grounded.citations] == ["S3", "S1", "S2"]


def test_sources_only_cited_by_unsupported_claims_are_not_cited(
    context: SourceContext,
) -> None:
    grounded = ground_answer(
        _answer(("أ", ["S2"]), ("وفقاً للمادة 69.", ["S1", "S3"])), context
    )

    assert [c.label for c in grounded.citations] == ["S2"]


def test_duplicate_ids_in_a_claim_are_collapsed(context: SourceContext) -> None:
    grounded = ground_answer(_answer(("أ", ["S1", "S1", "S2"])), context)

    assert grounded.claims[0].source_ids == ["S1", "S2"]


@pytest.mark.parametrize(
    "claims",
    [
        [("بلا مصدر", [])],
        [("وفقاً للمادة 69.", ["S1"]), ("بلا مصدر", [])],
        [("مصدر غير معروف", ["S7"])],
    ],
    ids=["uncited", "mismatch_and_uncited", "unknown_only"],
)
def test_answered_without_supported_claims_downgrades_to_no_source(
    context: SourceContext, claims
) -> None:
    grounded = ground_answer(_answer(*claims), context)

    assert grounded == GroundedAnswer(status=AnswerStatus.NO_SOURCE)
    assert grounded.claims == [] and grounded.citations == []
    assert grounded.has_unsupported_claims is False


@pytest.mark.parametrize(
    "answer",
    [
        LegalAnswer(status=AnswerStatus.NO_SOURCE),
        LegalAnswer(
            status=AnswerStatus.NEEDS_CLARIFICATION,
            clarification_question="هل العقد محدد المدة؟",
        ),
    ],
    ids=["no_source", "needs_clarification"],
)
def test_non_answered_statuses_pass_through(
    context: SourceContext, answer: LegalAnswer
) -> None:
    grounded = ground_answer(answer, context)

    assert grounded.status == answer.status
    assert grounded.clarification_question == answer.clarification_question
    assert grounded.claims == [] and grounded.citations == []


def test_grounded_answer_rejects_inconsistent_state() -> None:
    with pytest.raises(ValidationError):
        GroundedAnswer(status=AnswerStatus.ANSWERED)
    with pytest.raises(ValidationError):
        GroundedAnswer(status=AnswerStatus.NO_SOURCE, has_unsupported_claims=True)
    with pytest.raises(ValidationError):
        GroundedAnswer(status=AnswerStatus.NEEDS_CLARIFICATION)


# --- Excerpts -------------------------------------------------------------------


def test_excerpt_keeps_short_text_and_collapses_whitespace() -> None:
    assert make_excerpt("  لا يجوز\n\nفصل   العامل  ") == "لا يجوز فصل العامل"


def test_excerpt_truncates_on_a_word_boundary() -> None:
    words = [f"كلمة{i}" for i in range(200)]
    text = " ".join(words)

    excerpt = make_excerpt(text)

    assert len(excerpt) <= EXCERPT_MAX_CHARS and excerpt.endswith("…")
    assert excerpt[:-1].split(" ") == words[: len(excerpt[:-1].split(" "))]


def test_excerpt_of_one_long_word_is_hard_cut() -> None:
    excerpt = make_excerpt("ا" * 1000, max_chars=50)

    assert len(excerpt) == 50 and excerpt.endswith("…")


def test_citation_excerpt_is_truncated(context: SourceContext) -> None:
    long_text = " ".join(["العامل يستحق أجره كاملاً"] * 100)
    context = SourceContext.from_chunks([_chunk("111", text=long_text)])

    grounded = ground_answer(_answer(("أ", ["S1"])), context)

    assert len(grounded.citations[0].excerpt) <= EXCERPT_MAX_CHARS


# --- End to end with generate_structured ----------------------------------------


@pytest.mark.anyio
async def test_unknown_id_is_repaired_then_grounded(context: SourceContext) -> None:
    def respond(source_id: str) -> str:
        return json.dumps(
            {
                "status": "answered",
                "claims": [
                    {
                        "text": "مهلة الإخطار شهران وفقاً للمادة 111.",
                        "source_ids": [source_id],
                    }
                ],
            },
            ensure_ascii=False,
        )

    provider = MockLLMProvider(response_sequence=[respond("S9"), respond("S1")])

    result = await generate_structured(
        provider,
        [LLMMessage.user("ما مهلة الإخطار؟")],
        LegalAnswer,
        semantic_validator=make_source_validator(context),
    )

    assert result.ok and result.attempts == 2
    repair_request = provider.recorded_calls[1][-1].content
    assert "unknown source id; use only: S1, S2, S3" in repair_request
    grounded = ground_answer(result.value, context)
    assert grounded.status == AnswerStatus.ANSWERED
    assert grounded.claims[0].supported
    assert [c.label for c in grounded.citations] == ["S1"]


# --- Arabic-language guard -------------------------------------------------------

CHINESE_TAIL = "هل تعني أنك تريد معرفة كيفية إثبات عقد العمل即使翻译成中文如下"


@pytest.mark.parametrize(
    "text",
    [
        "مهلة الإخطار شهران وفقاً للمادة 111.",
        "يستحق العامل الأجر كاملاً وفقاً للمصدر S1.",
        "لا يجوز الخصم بأكثر من (10%) طبقاً لقانون العمل رقم 12 لسنة 2003.",
        "مدة الإجازة ٢١ يوماً وفقاً للمادة ٤٧.",
        "تنص المادة ۴۷ على إجازة سنوية مدتها ۲۱ يوماً.",
        "وفقاً لـ Egyptian Labor Law 12-2003 فإن مدة الاختبار لا تزيد على ثلاثة أشهر.",
        "مُدَّةُ الاخْتِبَارِ ثَلاثَةُ أَشْهُرٍ.",
    ],
    ids=[
        "plain",
        "latin-label",
        "latin-digits-percent",
        "arabic-indic-digits",
        "extended-arabic-indic",
        "short-latin-law-name",
        "diacritics",
    ],
)
def test_language_problem_accepts_arabic(text: str) -> None:
    assert language_problem(text) is None


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (CHINESE_TAIL, "non-Arabic script"),
        ("مدة الاختبار три месяца فقط.", "non-Arabic script"),
        ("The probation period may not exceed three months.", "no Arabic"),
        ("The probation period may not exceed three months وفقاً للمادة 33.", "mostly"),
        ("123 (10%) S1", "no Arabic"),
        ("مدة الاختبار ثلاثة أشهر Ωμέγα", "non-Arabic script"),
    ],
    ids=[
        "chinese-mid-sentence",
        "cyrillic",
        "english",
        "mostly-english",
        "no-letters-arabic",
        "greek",
    ],
)
def test_language_problem_rejects_non_arabic(text: str, reason: str) -> None:
    problem = language_problem(text)
    assert problem is not None and reason in problem


def test_arabic_ratio_threshold_is_documented() -> None:
    assert 0 < MIN_ARABIC_LETTER_RATIO <= 1


def test_validator_rejects_non_arabic_claim_without_echoing_it(
    context: SourceContext,
) -> None:
    answer = _answer(("مهلة الإخطار شهران.", ["S1"]), ("Notice is два months.", ["S1"]))
    errors = make_source_validator(context)(answer)
    assert len(errors) == 1
    assert errors[0].startswith("claims.1.text:")
    assert "Arabic" in errors[0]
    assert "Notice" not in errors[0] and "два" not in errors[0]


def test_validator_rejects_non_arabic_clarification_question() -> None:
    answer = LegalAnswer(
        status=AnswerStatus.NEEDS_CLARIFICATION, clarification_question=CHINESE_TAIL
    )
    errors = make_source_validator(SourceContext.from_chunks([]))(answer)
    assert len(errors) == 1
    assert errors[0].startswith("clarification_question:")
    assert "中" not in errors[0] and "تعني" not in errors[0]


def _clarification_json(question: str) -> str:
    return json.dumps(
        {"status": "needs_clarification", "clarification_question": question},
        ensure_ascii=False,
    )


@pytest.mark.anyio
async def test_non_arabic_output_is_repaired(context: SourceContext) -> None:
    provider = MockLLMProvider(
        response_sequence=[
            _clarification_json(CHINESE_TAIL),
            _clarification_json("هل أنت في فترة الاختبار؟"),
        ]
    )
    result = await generate_structured(
        provider,
        [LLMMessage.user("ينفع يمشوني؟")],
        LegalAnswer,
        semantic_validator=make_source_validator(context),
    )
    assert result.ok and result.attempts == 2
    repair_request = provider.recorded_calls[1][-1].content
    assert "clarification_question: contains letters from a non-Arabic script" in (
        repair_request
    )
    assert "中" not in repair_request


@pytest.mark.anyio
async def test_non_arabic_output_twice_falls_back_to_answer_failed(
    context: SourceContext,
) -> None:
    from services.rag.chain import AnswerFailure, answer_from_sources
    from services.rag.presenter import ReplyKind, present_outcome

    provider = MockLLMProvider(
        response_sequence=[_clarification_json(CHINESE_TAIL)] * 2
    )
    outcome = await answer_from_sources(
        "ينفع يمشوني؟", [_chunk("33"), _chunk("110")], provider=provider
    )
    assert not outcome.ok
    assert outcome.failure == AnswerFailure.SEMANTIC_INVALID
    assert outcome.attempts == 2
    reply = present_outcome(outcome)
    assert reply.kind == ReplyKind.ANSWER_FAILED
    assert "中" not in reply.model_dump_json()


def _card(text: str):
    context = SourceContext.from_chunks([_chunk("3").model_copy(update={"text": text})])
    return ground_answer(_answer(("أ", ["S1"])), context).citations[0]


def test_card_keeps_the_notes_whole_and_out_of_the_law_text() -> None:
    note = "قضت المحكمة الدستورية العليا (حكم 5) بعدم دستورية هذه المادة"
    body = "كلمة " * 200

    card = _card(f"{body}\n(ملاحظة: {note})")
    assert (card.excerpt, card.notes) == (make_excerpt(body), [note])
    plain = _card(body)
    assert (plain.excerpt, plain.notes) == (make_excerpt(body), [])


def test_card_of_a_repealed_article_quotes_nothing() -> None:
    notice = "المادة 3 من القانون رقم 25 لسنة 1920 ملغاة."

    card = _card(f"{notice}\n(ملاحظة: ملغاة بالمادة 24. المصدر: الجريدة)")

    assert card.excerpt == ""
    assert card.notes == [notice, "ملغاة بالمادة 24. المصدر: الجريدة"]
    # A law's own words about another repealed article stay law text.
    own = "تعتبر المادة 3 من القانون رقم 25 لسنة 1920 ملغاة."
    assert _card(own).excerpt == own


@pytest.mark.parametrize(
    ("named", "source", "supported"),
    [
        ("18 مكرر (ثالثا)", "18 مكررا ثالثا", True),
        ("18 مكرر 3", "18 مكررا ثالثا", True),
        ("١٨ مكررا (٣)", "18 مكررا ثالثا", True),
        ("(18) مكرر/3", "18 مكررا ثالثا", True),
        ("18 مكرر (ثالثا)", "18 مكررا", False),
        ("18 مكرر 3", "18 مكررا", False),
        ("18 مكرر 9", "18 مكررا", False),
        ("18 مكررا (أ)", "18 مكررا", False),
        ("18 مكررا سابعا", "18 مكررا", False),
        ("18 مكررا", "18 مكررا", True),
        ("18 مكررا (الفقرة الثالثة)", "18 مكررا", True),
        ("18 مكررا، 3 سنوات", "18 مكررا", True),
    ],
)
def test_every_spelling_of_a_bis_article_is_its_own_article(
    named: str, source: str, supported: bool
) -> None:
    context = SourceContext.from_chunks([_chunk(source)])
    answer = _answer(("أ", ["S1"]), (f"وفقاً للمادة {named}.", ["S1"]))

    assert ground_answer(answer, context).claims[1].supported is supported


@pytest.mark.parametrize(
    ("text", "supported"),
    [
        ("المادة 18 من القانون رقم 25 لسنة 1929.", True),
        ("المادة 18 من المرسوم بقانون رقم ٢٥ لسنة ١٩٢٩.", True),
        ("المادة 18.", True),
        # The number after «المعدل بـ» is the amending law's.
        ("المادة 18 من القانون المعدل بالقانون رقم 100 لسنة 1985.", True),
        ("المادة 18 من القانون رقم 25 لسنة 1929 المعدل بالقانون 100/1985.", True),
        ("المادة 18 من القانون رقم 1 لسنة 2000.", False),
        ("المادة 18 من القانون رقم 25 لسنة 1920.", False),
    ],
)
def test_a_named_law_must_be_the_cited_sources_law(text: str, supported: bool) -> None:
    chunk = _chunk("18").model_copy(
        update={"source_name": "المرسوم بقانون الخاص بالأحوال رقم 25 لسنة 1929"}
    )
    context = SourceContext.from_chunks([chunk])

    claim = ground_answer(_answer(("أ", ["S1"]), (text, ["S1"])), context).claims[1]

    assert claim.supported is supported


def test_a_source_without_a_law_number_is_matched_by_article_only() -> None:
    chunk = _chunk("18").model_copy(update={"source_name": "الدستور المصري"})
    answer = _answer(("المادة 18 من القانون رقم 1 لسنة 2000.", ["S1"]))

    grounded = ground_answer(answer, SourceContext.from_chunks([chunk]))

    assert grounded.claims[0].supported
