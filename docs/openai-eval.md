# Evaluations on the OpenAI model (SCRUM-486)

SCRUM-486 asks to repeat the retrieval (Hit@5), citation-correctness and prompt evaluations on the OpenAI model, and compare them with qwen2.5.

**Status: ready to run, not run yet.** There is no OpenAI API key on the machine that ran this. Everything below runs as soon as `OPENAI_API_KEY` is set.

## What changes with the model, and what doesn't

- **Hit@5 does not change.** Retrieval uses the embedding model (`snowflake-arctic-embed2`), not the answer model. The same question finds the same articles whichever model answers. Hit@5 would only change if OpenAI also rewrote the question, as the follow-up rewrite (SCRUM-573) does; that path isn't on by default. So there is nothing to re-run for Hit@5. The current numbers are in `docs/retrieval-baseline-report.md` and `docs/more-laws.md`.
- **Citations and answers do change.** `scripts/rag_prompt_eval.py` measures them: 28 fixed cases (20 to answer, 5 with the right article removed, 3 that need a question back). It reports the status accuracy, whether the gold article was cited, citation precision and unsupported claims. The sources are fixed, so only the model and the prompt differ.

## How to run

`rag_prompt_eval.py run` now takes `--provider openai`. The client is built from the app's settings exactly as the app's factory builds it (`OPENAI_MODEL`, `OPENAI_REASONING_EFFORT`, `OPENAI_TIMEOUT_SECONDS` 30 s, `OPENAI_TOTAL_DEADLINE_SECONDS` 60 s, `LLM_MAX_ATTEMPTS`, ...; a test checks that the two match), so a temporary error such as a 429 is retried as in the chat. It reads the repository's `.env` like the app, so it needs the app's settings (`DATABASE_URL` and the rest), even though it doesn't use the database. `--model`, `--api-base` and `--timeout` (per attempt) override the settings; a longer `--timeout` raises the total deadline too, so every attempt and the waits between them still fit (a test runs the real retry loop on a fake clock). As in the app: the default outbound redaction filter is registered, and each case has its own redaction scope. The cases are invented labour questions with public law text. Before the run, it prints the estimated input tokens (about 47,600 for the 28 cases, one attempt each): the full messages the chain sends, including the sources' wrapping and the JSON-schema instructions.

```
cd backend
# OPENAI_API_KEY in the environment (never in a file in the repo); the model is the app's OPENAI_MODEL
uv run python scripts/rag_prompt_eval.py run --label openai --provider openai
uv run python scripts/rag_prompt_eval.py compare qwen2.5-7b-2026-12 openai
```

The run also records the tokens used (`Tokens in / out`). The redaction filter needs `REDACTION_ENCRYPTION_KEY` and `REDACTION_HMAC_KEY`, as for the app with `LLM_PROVIDER=openai`.

Tested end to end with `--provider openai --api-base http://localhost:11434 --model qwen2.5:3b` (Ollama's OpenAI-compatible API stands in for OpenAI): the request with `reasoning_effort` and without `temperature`, the outbound filter, the scope and the token counts all work. That check needed longer `OPENAI_TIMEOUT_SECONDS`/`OPENAI_TOTAL_DEADLINE_SECONDS` because the model ran on a CPU; leave them at the app's values for the real run. A missing or rejected key, or a request OpenAI refuses, stops the run with a `[!]` message and a non-zero exit code. During the run, the decision comes from the error itself, not the failure label: a rejected key, a missing model, a bad setting or a 429 (rate limit or used-up quota) stops the run at once; a network failure or timeout is scored as a failed case, and 3 in a row stop the run. A refused answer or one rejected request (400/422) is a failed case and the run goes on. When the run stops, the finished cases go to `<label>.partial.json` and no full results file is written.

## qwen2.5 baseline on today's code

The November report (`docs/prompt-eval-report.md`) used the prompt of that time. To compare like with like, qwen2.5:7b was run again on the same 28 cases with today's prompt and chain (label `qwen2.5-7b-2026-12`).

Run on 2026-12-26 on a free Google Colab T4 GPU (Ollama, same model and settings as the app; the laptop CPU took 8+ minutes per answer). `baseline` is the November run of the kept prompt.

| Metric | baseline | qwen2.5-7b-2026-12 |
|---|---|---|
| First-try parseable JSON | 28/28 (100%) | 28/28 (100%) |
| First-try valid (schema + sources) | 25/28 (89%) | 25/28 (89%) |
| Final status accuracy | 22/28 (79%) | 22/28 (79%) |
|   expected answered | 20/20 (100%) | 20/20 (100%) |
|   expected needs_clarification | 0/3 (0%) | 0/3 (0%) |
|   expected no_source | 2/5 (40%) | 2/5 (40%) |
| Gold article cited (positives) | 20/20 (100%) | 20/20 (100%) |
| Citation precision (gold / all cited) | 20/29 (69%) | 20/29 (69%) |
| Citation precision, positives only | 20/20 (100%) | 20/20 (100%) |
| Unsupported claims | 0 | 0 |
| Fallbacks (no answer) | 0 | 0 |
| Repairs (>1 attempt) | 2 | 3 |
| Outputs with colloquial terms | 0/28 (0%) | 0/28 (0%) |
| Latency p50 | 31.6 s | 3.0 s |
| Latency p95 | 58.8 s | 7.3 s |
| Tokens in / out | 0 / 0 | 44,445 / 3,209 |

- **Same quality as in November:** every case gets the same status, and the same articles are cited. Today's code didn't change what qwen answers.
- **Still weak in the same places:** it asks no question on the 3 cases that need one (0/3 `needs_clarification`), and says "no source" in only 2 of the 5 cases where the right article was removed. Of the other 3, neg-02 answers from a nearby article (58 instead of 60), and neg-01 and neg-05 ask an unneeded question and cite nothing. So 7b does ask questions back, just on the wrong cases. These are what OpenAI should be checked on.
- **Tokens:** qwen used 44,445 input tokens (31 calls, with 3 repairs). The script's estimate (characters ÷ 2.5) is about 47,600 for one call per case. An earlier version counted only the prompt, the sources and the question, and gave about 30,000. OpenAI's tokenizer differs from qwen's, so its real count is only known after the run, which records it.
- The GPU latency (3 s) is not what the app gets on a laptop CPU.

## A bigger model: qwen2.5:14b (2026-12-29)

There is no OpenAI key yet, so the stronger model checked is qwen2.5:14b, run exactly like the 7b one (free Colab T4 GPU, Ollama, the same 28 cases and the same system prompt, sha256 `83a71b5cf7c96e68`). Results: `backend/data/eval/results/qwen2.5-14b-2026-12.{json,md}`.

The cases and every article number below refer to Law 12/2003 (`backend/data/labor_law.jsonl`), not to Law 14/2025.

| Metric | qwen2.5-7b-2026-12 | qwen2.5-14b-2026-12 |
|---|---|---|
| First-try parseable JSON | 28/28 (100%) | 28/28 (100%) |
| First-try valid (schema + sources) | 25/28 (89%) | 28/28 (100%) |
| Final status accuracy | 22/28 (79%) | 25/28 (89%) |
|   expected answered | 20/20 (100%) | 20/20 (100%) |
|   expected needs_clarification | 0/3 (0%) | 0/3 (0%) |
|   expected no_source | 2/5 (40%) | 5/5 (100%) |
| Gold article cited (positives) | 20/20 (100%) | 20/20 (100%) |
| Citation precision (gold / all cited) | 20/29 (69%) | 20/24 (83%) |
| Unsupported claims | 0 | 1 (+1 dropped, see clar-01) |
| Repairs (>1 attempt) | 3 | 0 |
| Latency p50 / p95 (T4 GPU) | 3.0 s / 7.3 s | 7.4 s / 22.6 s |
| Tokens in / out | 44,445 / 3,209 | 40,323 / 3,146 |

- **It refuses correctly.** 14b says "no source" in all 5 cases where the right article was removed (7b: 2 of 5). Of 7b's 3 misses, only one was a wrong answer with a real citation (neg-02, answered from Article 58); the other two asked an unneeded question and cited nothing. So for misleading cited answers in these 5 cases the gap is 0/5 vs 1/5. That one is the most serious kind of error, because a wrong answer with a real citation looks trustworthy.
- **14b also made a legal error that no metric caught.** In pos-03 it says the court issues an enforceable judgment dismissing the worker within 15 days («تقرر المحكمة العمالية حكماً واجب النفاذ بفصل العامل خلال خمسة عشر يوماً»), citing Article 71. Article 71 says the court must decide the employer's dismissal *request* within 15 days, and it may refuse it. The claim is marked supported. 7b's answer to the same case doesn't have this error. The metrics check labels and article numbers, not whether a claim matches the text of the law. pos-03 is one example: the claims weren't all checked against the law.
- **Cleaner output:** every first answer is valid, so no repairs are needed.
- **Clarification cases: 0/3 for both models, but they fail differently.** 14b answers all three and never returns `needs_clarification` in any of the 28 cases. On clar-01 it answered too: the citation check wrongly rejected its only claim (see the next point), so `ground_answer` turned the answer into `no_source`. 7b asks questions back, but on the wrong cases (neg-01, neg-05). Since the two models behave differently on the same prompt, the cause may be the prompt, the test cases or the model; worth a separate look.
- **The checker rejected two 14b claims, and both were false alarms.** On clar-01 the claim names Article 69 and cites Article 110, and Article 110 itself says «إلا في حدود ما ورد بالمادة (69) من هذا القانون أو ثبوت عدم كفاءة العامل». Here the rule threw away the whole answer. On pos-03 the claim mentions Article 122, and Article 71 itself says «طبقاً لنص المادة (122)». Both claims do break the prompt's rule to name only the articles they cite. With the clar-01 claim accepted, citation precision would be 20/25 (80%); status accuracy stays 25/28, because that case should have asked a question. `_ground_claim` flags any article number other than the cited source's own, even when the cited text contains it. That rule (`services/rag/citations.py`) is outside this PR; it needs its own ticket, covering both cases.
- **Cost of size:** about 2.5x slower on the same GPU, and it needs about 9 GB of GPU memory. On the laptop CPU, where 7b already takes minutes per answer, 14b is not practical; it needs a GPU server.

## Not done

- The OpenAI run itself: it needs a key (the team's OpenAI account) and a model name. The 14b run above stands in for "a stronger model" until then.
- The cost cap (`LLM_PRICES`, monthly budget) applies to the app, not to this script. The run prints its token use, so the cost can be checked afterwards.
