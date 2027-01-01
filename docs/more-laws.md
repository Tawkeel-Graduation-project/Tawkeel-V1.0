# More laws in the chat: Consumer Protection and Personal Data (SCRUM-510, part 1)

SCRUM-510 asks for laws beyond labour, so the assistant isn't labour-only. This first part covers the two laws already read from the Official Gazette and in `backend/data/laws/`:

| Law | File | Articles |
|---|---|---|
| Consumer Protection Law 181/2018 (قانون حماية المستهلك) | `consumer-181-2018.jsonl` | 81 (5 issuing + 76) |
| Personal Data Protection Law 151/2020 (قانون حماية البيانات الشخصية) | `personal-data-151-2020.jsonl` | 56 (7 issuing + 49) |

The civil code, personal status, rent and commercial laws named in the ticket are **not done**. The team must first decide which laws, and find their Gazette sources.

## How to load

`scripts/load_corpus.py` already reads these files: law names, issuing articles kept apart as «(مواد الإصدار)». No code change was needed.

```
cd backend
uv run python scripts/load_corpus.py data/laws/consumer-181-2018.jsonl
uv run python scripts/load_corpus.py data/laws/personal-data-151-2020.jsonl
```

Each command only adds articles. It doesn't delete anything; these laws repeal nothing that is loaded.

## Evaluation questions

`backend/data/eval/retrieval_eval_set_consumer_personal.jsonl` has 23 questions: 13 on consumer protection (`ret-c01`–`ret-c13`) and 10 on personal data (`ret-p01`–`ret-p10`).

- 13 come from the Sprint 4 corpus check (`eval/questions.csv`), where Esraa checked each one against its article.
- 10 are new, written the way clients ask («اشتريت حاجة أونلاين ومش عاجباني، ليا حق أرجعها؟»). Each gold article was chosen by reading its text; the `notes` field says what the article says.
- All are `lawyer_verified: false`.

## Results (2026-12-26)

Local database with all three laws loaded (448 articles), `snowflake-arctic-embed2`. **Measured with the old threshold, `RETRIEVAL_MIN_SCORE=0.40`.** The default is now 0.43; [its effect](#with-the-new-threshold-043) is below.

Two views:

- **Hit@k (own law):** the first k chunks of the question's own law, as `eval_retrieval.py` scores since #546.
- **Chat:** what the chat reads: its top 3 chunks from **any** law, refused below `RETRIEVAL_MIN_SCORE` (0.40 in these runs; the default is now 0.43), then without chunks farther than `RAG_MAX_DISTANCE`, as the chat drops them. `RAG_MAX_DISTANCE` is unset by default, so these runs dropped nothing. This view is new in `eval_retrieval.py`, and it shows when another law takes one of the chat's places.

| Questions | Database | Hit@1 | Hit@3 | Hit@5 | Chat: right article in its 3 sources |
|---|---|---|---|---|---|
| Consumer + personal data (23) | 3 laws | 65% | 91% | 96% | 21/23 (91%) |
| Labour 14/2025 (35) | 3 laws | 80% | 91% | 97% | 32/35 (91%) |
| Labour 14/2025 (35) | Law 14/2025 only | 80% | 91% | 97% | 32/35 (91%) |

What this shows:

- **Loading the two laws doesn't hurt labour questions.** The labour numbers are the same with and without them. In one labour question (ret-004), a personal-data article took the chat's third place, but that question already missed with labour law alone.
- **The new laws are found well.** In 4 of the 23 questions another law's article appears among the chat's 3 sources, but it never pushed the right article out.
- **Two misses:** ret-c13 («الإعلان قال المنتج أصلي وطلع تقليد») found art. 9 only at rank 4. ret-p10 (the penalty for not reporting a breach) found the other penalty articles (36, 37, 41) but not art. 38.
- At 0.40 no question was refused. The lowest best score was 0.41.

### With the new threshold (0.43)

The default was raised to 0.43 for Law 14/2025 alone (SCRUM-508). Applied to the same scores:

| Questions | At 0.40 | At 0.43 |
|---|---|---|
| Consumer + personal data (23) | 21/23 | **19/23** |
| Labour 14/2025 (35), 3 laws | 32/35 | 32/35 |

The chat would refuse ret-c10 (0.41) and ret-p08 (0.42), although it had found the right article for both. **When these laws are loaded, measure the threshold again with `scripts/measure_retrieval.py`, or set `RETRIEVAL_MIN_SCORE` for that server.**

Full output: `backend/data/eval/results/retrieval_consumer_personal.json` and `retrieval_law14_2025_three_laws.json`.

## Limits

- **OCR:** these two files were checked by sample only (their PDFs have no usable text layer), so they probably still have OCR mistakes. The labour file was checked in full.
- 23 questions, chosen by one person, not by a lawyer.
- Not checked: answer quality. The prompt has no labour-only wording, so it should work, but no answers were generated for these laws.
- The frontend's mock chat (`frontend/src/lib/chat/mock-stream.ts`) still shows Law 12/2003 replies. It isn't used with the real backend.

## Not done yet

1. Decide with the team whether to load these two laws on the shared database before the January demo. The numbers above say it is safe for labour questions.
2. The other laws in the ticket: which ones, their Gazette sources and usage terms, then OCR, checking and questions, as for these.
