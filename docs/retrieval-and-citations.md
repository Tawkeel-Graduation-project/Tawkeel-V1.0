# Retrieval and citations (SCRUM-451)

How the legal assistant finds articles and cites them, how that has been tested, and what is still unknown. The step-by-step flow is in [ai.md](ai.md#how-the-legal-assistant-answers); settings are in [configuration.md](configuration.md).

## What it does

1. **Find:** the question is embedded with `Snowflake/snowflake-arctic-embed-l-v2.0`, and the 3 closest articles are taken from `legal_chunks` by cosine similarity (`RAG_CHAT_TOP_K=3`). Search uses vectors only, with no keyword search and no reranker.
2. **Refuse when unsure:** if the best score is below `RETRIEVAL_MIN_SCORE` (0.40), the assistant answers "no reliable source" and the model is never called.
3. **Answer from the articles only:** the model reads only the parts of each article closest to the question (`RAG_CHAT_SOURCE_CHARS`, 1,000 characters), not whole articles. Our notes on an article (amended, repealed, struck down) are added whole on top of that. It writes at most 3 sentences, each naming the articles it relies on. Answer repair is off (`RAG_REPAIR_ANSWERS=false`).
4. **Check the citations:** `services/rag/citations.py` marks a sentence «غير موثّقة» when it cites no article that was found, or names an article that its sources don't back. Only the singular form مادة/ماده is checked: «وفقاً للمادتين 69 و70» or «المواد» are not.
   - **The number must match** the article it cites. «18 مكررا» is an article of its own, not article 18.
   - **If the sentence also names the law,** the law must match too: «المادة 18 من القانون رقم 1 لسنة 2000» fails when the source is article 18 of Law 25/1929.
   - **An article it doesn't cite is accepted in two cases:** the sentence names its law and the cited text names that same article of that law, as our notes do; or the sentence says the article is repealed, and the cited notice covers it («المواد من 54 إلى 80 … ملغاة»).

One chunk is one article. A comparison in SCRUM-316 backed that choice (see below).

## How it has been tested

Four evaluations exist. **None of them tests the live chat end to end**, and each one measured a different part:

| What was measured | Ticket | Setup | Result |
|---|---|---|---|
| Choice of embedding model | SCRUM-318 | 80 questions, Law 12/2003, seven models and keyword search compared | arctic-embed-l-v2.0: correct article in the top 5 for 73 of 80 (0.912), in the top 3 for 0.888 |
| Retrieval in the app (Hit@5) | SCRUM-425, SCRUM-583 | 35 questions, pgvector, the real embedder | Law 12/2003: **not run**. Law 14/2025, first local run (#546): Hit@5 34/35, Hit@3 32/35. Questions not lawyer-checked |
| Answers and citations, with sources given | SCRUM-325 | 28 cases, `qwen2.5:7b`, the right article placed among 3 random ones, **whole articles, repair on** | The right article cited in 20 of 20 answerable cases; no-source cases handled correctly 2 of 5; never asked a clarifying question (0 of 3) |
| Citation correctness on our own corpus | SCRUM-283 | 20 questions on Laws 14/2025, 151/2020 and 181/2018; keyword search (BM25); Gemini as the model | 60 of 66 claims supported by the article they cite, 3 partly, 3 not |

Details: [embedding-model-comparison.md](embedding-model-comparison.md), [retrieval-baseline-report.md](retrieval-baseline-report.md) and [prompt-eval-report.md](prompt-eval-report.md). The SCRUM-283 and SCRUM-316 files (rubric, claim sheet, answers, questions, chunk comparison) are in [evidence/sprint4-retrieval/](evidence/sprint4-retrieval/), copied from Esraa's private data-layer repository.

### Chunk size (SCRUM-316)

On the same 20 questions with keyword search, one chunk per article did at least as well as one chunk per numbered item, with about half as many chunks:

| Chunks | Count | Right article first | In the top 5 |
|---|---|---|---|
| One per article | 448 | 0.75 | 0.90 |
| One per item | 840 | 0.75 | 0.85 |

Both use the normalized search text. Two questions (Q02 and Q10) miss in every setup. These are ranking misses, not errors in the law text.

## Known limits

- **The app's retrieval has been measured once, locally, on Law 14/2025** (#546, not merged yet). The Law 12/2003 baseline was never run, and the 0.912 figure comes from an offline comparison of models.
- **The chat reads excerpts with repair off; SCRUM-325 tested whole articles with repair on.** Its 20/20 does not carry over: if a condition in an article falls outside the excerpt, the model answers without it.
- **The chat reads 3 articles, but the tests measure the top 5.** An article ranked 4th or 5th counts as found in the tests but never reaches the model. Read Hit@3 (already computed by `backend/scripts/eval_retrieval.py`), not only Hit@5.
- **The citation check looks at singular article numbers, not meaning.** Dual and plural forms (المادتين، المواد) are not checked at all. A sentence that reverses its article («يجوز» where the article says «لا يجوز») passes if it cites the right number. This happened in SCRUM-325 and was caught only by reading the answers. Any change to the prompt or the model needs that manual check.
- **The model prefers answering to refusing.** When no article answered the question, it said "no source" in only 2 of 5 cases. When a fact was missing, it answered anyway in all 3 cases instead of asking.
- **Small samples:** 20 to 80 questions per test. One question moves a rate by 3 to 5 points, so small differences between runs mean nothing.
- **No question set has been checked by a lawyer yet.**
- **The chat's corpus on the shared database is still Law 12/2003,** which Law 14/2025 replaced. The 0.40 threshold was calibrated on it.
- **Issuing articles and body articles share numbers:** 1-8 in Law 12/2003, 1-13 in Law 14/2025. For question sets that name their law, `backend/scripts/eval_retrieval.py` tells them apart (#545, not merged yet). The Law 12/2003 set is still scored by digits only.

## After Law 14/2025 is loaded (SCRUM-582, SCRUM-583)

1. Map the evaluation questions to Law 14/2025 articles (in #545, not merged yet), and have a lawyer check the mapping.
2. Teach `backend/scripts/eval_retrieval.py` to tell issuing articles from body articles (in #545, not merged yet).
3. Run it and record Hit@3, Hit@5 and MRR in [retrieval-baseline-report.md](retrieval-baseline-report.md) (first local run in #546, not merged yet; repeat on the shared database).
4. From `backend/`, re-run `uv run python -m scripts.measure_retrieval` and recalibrate `RETRIEVAL_MIN_SCORE`.
5. Read a sample of answers for reversed rules, using the SCRUM-283 rubric: supported, partly supported, not supported, wrong article, no citation.
