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

Run it with `backend/scripts/eval_followup.py` (local database with Law 14/2025 loaded, Ollama running).

## Results (2026-12-26)

Measured on Noura's SCRUM-573 branch (`feat/scrum-573-followup-rewrite`, commit `9ffbefc`), because that code is not in `main` yet. Rewrite model: `qwen2.5:7b` on Ollama (CPU, timeout 600 s). Embeddings: `snowflake-arctic-embed2`. Top 5 from Law 14/2025 only. Full output: `backend/data/eval/results/followup_retrieval.json`.

| Query searched | Gold in top 3 | Gold in top 5 |
|---|---|---|
| Follow-up alone (chat before 573) | 8/22 | 9/22 |
| `rewrite_followup` | 21/22 | 21/22 |
| Joined fallback | 20/22 | 21/22 |

By category (gold in top 5, alone → rewrite):

| Category | Cases | Alone | Rewrite | Joined |
|---|---|---|---|---|
| ellipsis | 12 | 2 | 11 | 12 |
| condition | 6 | 4 | 6 | 5 |
| chained | 1 | 0 | 1 | 1 |
| topic_shift | 1 | 1 | 1 | 1 |
| standalone | 2 | 2 | 2 | 2 |

What this shows:

- The rewrite works: 9/22 → 21/22 in the top 5. It passes both checks above: clearly better than the follow-up alone, and not worse than the joined fallback.
- The follow-up detector agreed with the label in 22/22 cases, and both `standalone` questions came back unchanged.
- The model's rewrite was used in 11 cases; in 9 the code fell back to the joined query (the model's output was not accepted), and 2 were standalone. The fallback is doing a lot of the work, so the result depends on it.
- The one miss is FU-07 (model rewrite): the joined query found it at rank 1. FU-11 is the reverse: the model rewrite found article 121 at rank 1 and the joined query missed it.

Limits of this run: one run, one model, 22 cases. The rewrite was slow on this CPU; a GPU or hosted model would change speed, not these hit counts, unless it changes which rewrites are accepted.

## Limits

- 22 chats: enough to see whether the rewrite helps, not to give a precise rate.
- All labour law. The earlier answers are stand-ins, so a rewrite that leans on the answer text is not tested.
- One person chose the gold articles.
