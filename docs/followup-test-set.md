# Follow-up test conversations (SCRUM-574)

`backend/data/eval/followup_test_set.jsonl` holds 22 short chats that end with a follow-up question, such as «وإذا كان العقد شفهي؟» after a question about written contracts. It is for checking the follow-up rewrite (SCRUM-573): does the chat find the right article for the follow-up, with and without the rewrite? `backend/tests/test_followup_test_set.py` checks the file.

## What is in it

| Category | Count | Example |
|---|---|---|
| `ellipsis`: the topic is left out | 12 | «وفي الأسبوع؟» after a question about daily working hours |
| `condition`: a new condition on the same topic | 6 | «طب ولو عديت عشر سنين؟» after the first year's annual leave |
| `chained`: a second follow-up in a row | 1 | «وذوي الإعاقة؟» after two questions on annual leave |
| `topic_shift`: opens like a follow-up but changes topic | 1 | «بالنسبة للعامل الأجنبي، العقد لازم يكون بالعربي؟» after a resignation question |
| `standalone`: a new full question, to be searched as it is | 2 | «والدي عنده ٥٥ سنة…», where و is part of the word |

Each line has:

- `turns`: the earlier messages, user and assistant in turn. The assistant's messages only name the topic («أجاب المساعد عن مدة فترة الاختبار.»), so the set makes no legal claims of its own.
- `followup`: the client's new message.
- `expected_followup`: whether it should be treated as a follow-up. All 22 agreed with `looks_like_followup` from SCRUM-573 when the set was written; once SCRUM-573 is in `main`, a test should check this for every case.
- `standalone`: a reference rewrite, for reading the model's rewrites against. It isn't an exact-match target.
- `gold`: the Law 14/2025 article(s) that answer the follow-up, for example `{"part": "code", "article": "90"}`. FU-01 has two: articles 88 and 89.

## How the gold articles were chosen

Each gold article was picked by reading its text in `backend/data/laws/labor-14-2025.jsonl` and checking that it answers the follow-up. For example, article 90 says the probation period can't be set more than once with one employer. **No lawyer has checked them** (`lawyer_verified: false`).

## How to measure

For each case, retrieve the top 3 and top 5 articles for:

1. the follow-up alone, as the chat did before SCRUM-573;
2. the query the rewrite produces (`rewrite_followup`);
3. the fallback, the earlier question joined with the follow-up (`joined_query`).

Report how often a gold article is found for each, overall and by category. The rewrite is working if 2 beats 1 clearly and isn't worse than 3, and the two `standalone` cases come back unchanged.

Run it with `backend/scripts/eval_followup.py` (local database with Law 14/2025 loaded, Ollama running). **It needs SCRUM-573** (`services/rag/followup.py` and `RAG_FOLLOWUP_TIMEOUT_SECONDS`), which is not on `main` yet: on `main` alone it stops with an import error. Until 573 is merged, run it on a local branch with both (main and the 573 commit). It uses the chat's embedder (`EMBEDDING_PROVIDER`), warms the model up once before the first rewrite, and waits for a timed-out rewrite to end before the next case. `--timeout` above `LLM_TIMEOUT_SECONDS` raises the HTTP timeout too. A run with failed cases exits with an error and never replaces the results file: it is written to `followup_retrieval.partial.json`. A case whose rewrite fell back because the model call failed (`fallback_reason` `error:...`, e.g. a 429 from a hosted model) counts as failed too; a timeout or a rejected rewrite is a real result. So is a timeout whose leftover call later ends in an HTTP timeout (`abandoned_error: http_timeout`), but if it later ends in another error, such as a 500 when Ollama runs out of memory (`abandoned_error: error:...`), the model was broken, not slow, and the case counts as failed.

## Results (runs of 2026-12-26 to 2026-12-29)

Measured on Noura's SCRUM-573 branch (`feat/scrum-573-followup-rewrite`, commit `9ffbefc`), because that code is not in `main` yet. Rewrite model: `qwen2.5:7b` on Ollama (CPU). Embeddings: `snowflake-arctic-embed2`. Local database with Law 14/2025 only (body and issuing articles).

Two views of each query:

- **Law 14/2025 top 5:** the nearest 5 chunks of Law 14/2025, filtered in SQL and searched exactly (no approximate index), so other laws in the database can't change it. This measures the query itself.
- **Chat:** what the chat reads: a separate search for its top 3 (`RAG_CHAT_TOP_K`) from every loaded law, made the way the chat makes it, refused when the best score is below `RETRIEVAL_MIN_SCORE` (0.40), as `answer_from_sources` does.

### SCRUM-573 branch, Law 14/2025 only, 20 s timeout

Full output: `backend/data/eval/results/followup_retrieval.json`.

| Query searched | Law 14 top 5 | Chat: gold among its 3 sources | Chat refused |
|---|---|---|---|
| Follow-up alone (chat before 573) | 9/22 | 5/22 | 16/22 |
| `rewrite_followup` | 21/22 | 19/22 | 2/22 |
| Joined fallback | 21/22 | 19/22 | 2/22 |

- **Every model rewrite timed out** on this CPU (20 of 20 follow-ups), so the chat used the joined fallback each time. The run records why each rewrite fell back (`fallback_reason`: timeout, error or rejected output): all 20 are `timeout`. The 2 standalone questions were left unchanged, as they should be. Rewrite and joined are the same numbers for that reason.
- **Most likely the CPU; not proven.** This run (2026-12-29, one clean run, 0 failed cases) warms the rewrite model up once (88 s) and uses the chat's HTTP timeout (120 s). The embeddings run on a second Ollama model, and the run did not check (`ollama ps` or Ollama's `load_duration`) that both stayed loaded. If the laptop had to unload `qwen2.5:7b` between cases, some rewrites paid for reloading it, which alone takes longer than 20 s. The retrieval scores are not affected, because they measure the joined fallback. A rewrite that times out keeps running in its thread (a timeout can't stop it), so the script now waits for it to end before the next case: no case competes with the previous one's leftover request. It also records how long each abandoned rewrite took in all (`abandoned_rewrite_seconds`): **every one of the 20 took longer than 20 s on its own**, from 23 s to 123 s (median 99 s; the laptop's speed varies: the 2026-12-27 run took 22 s to 104 s, median 39 s). 12 of them answered late; 8 ran into the 120 s HTTP timeout (`abandoned_error: http_timeout`); none ended in an error. This run uses the separate chat search and the SQL filter above; every rank, list of found articles and chat result is the same as in the 2026-12-27 run, for all 66 queries.
- Even so, the 573 change helps a lot: the chat finds the gold article for 17 of the 20 follow-ups instead of 3/20 (19/22 and 5/22 with the 2 standalone questions, which the rewrite leaves unchanged). Alone, most follow-ups («ينفع يعيدوها تاني؟») score under 0.40 and the chat refuses them (16/22).
- Misses in the chat: FU-11 (gold not found), FU-15 and FU-19 (refused, best score 0.36 and 0.35).
- The follow-up detector agreed with the label in 22/22 cases.

By category (chat, gold among its sources):

| Category | Cases | Alone | Rewrite/joined |
|---|---|---|---|
| ellipsis | 12 | 1 | 12 |
| condition | 6 | 1 | 4 |
| chained | 1 | 0 | 0 |
| topic_shift | 1 | 1 | 1 |
| standalone | 2 | 2 | 2 |

### When the model rewrite has time (600 s)

Earlier run, Law 14/2025 top 5 only (no chat view): `backend/data/eval/results/followup_retrieval_timeout600.json`. The model rewrite was used for 11 follow-ups, and the joined fallback for 9. That run didn't record why those 9 fell back: a timeout (qwen2.5:7b on this CPU can take minutes), an error, or `clean_rewrite` rejecting the model's text. If some were rejected rewrites, a faster model would not fix them, so a faster model may help fewer follow-ups than the 20 s result suggests. A run with a faster model and `fallback_reason` recorded would tell. Rewrite 21/22, joined 21/22, alone 9/22 in the top 5. Where the model rewrite and the joined query differ (the 11 model rewrites):

| Case | Category | Model rewrite rank | Joined rank | In the chat's top 3 |
|---|---|---|---|---|
| FU-11 | condition | 1 | not found | model wins |
| FU-19 | chained | 1 | 4 | model wins |
| FU-07 | ellipsis | not found | 1 | joined wins |
| FU-17 | condition | 2 | 1 | both |
| FU-20 | topic_shift | 2 | 1 | both |

So in the chat's top 3 the model rewrite finds the gold in 2 cases the joined query misses, and misses 1 it finds. It ranks lower on FU-17 and FU-20, still inside the top 3. FU-19 is the only chained follow-up; a chained question is where joining the last question with the new one is weakest, so the model rewrite is worth keeping for it. It just can't finish within 20 s on CPU; with a faster model (GPU or hosted) it should be the first choice, with the joined query as the fallback. One chained case is too few to say how often this happens.

### Not measured

The local database has only Law 14/2025. With Law 12/2003 also loaded, its chunks could take places in the chat's top 3. Once #567 is merged and run, the database holds only Law 14/2025, which is what was measured here.

## Limits

- 22 chats: enough to see whether the rewrite helps, not to give a precise rate.
- All labour law. The earlier answers are stand-ins, so a rewrite that leans on the answer text is not tested.
- One person chose the gold articles.
