# AI features: how they run

What each feature does, how it is tested and its limits are in [ai-features.md](ai-features.md); this page covers running, tuning and evaluating the models. How the legal assistant and the intake agent work. Installation is in [setup.md](setup.md#local-ai-legal-assistant-and-intake-agent). Back to the [README](../README.md).

## How the legal assistant answers

1. The question is embedded and the 3 closest articles are found (`RAG_CHAT_TOP_K`).
2. If the closest article's confidence (cosine similarity) is below `RETRIEVAL_MIN_SCORE` (0.43), it answers "no reliable source" without calling the model. The value was calibrated on Labour Law 14/2025 with `uv run python -m scripts.measure_retrieval` (answerable questions scored 0.45–0.67, unrelated ones 0.22–0.41); re-run it after changing the corpus or the embedder. You can pass your own questions: `uv run python -m scripts.measure_retrieval "سؤال"`.
3. The model reads the parts of each article closest to the question (`RAG_CHAT_SOURCE_CHARS`) and writes at most 3 sentences (`RAG_CHAT_MAX_CLAIMS`). `POST /client/chat/stream` sends each sentence as soon as it is written and checked against the articles, then the final reply with citations.
4. Sentences citing a wrong article are marked «غير موثّقة» instead of regenerating the whole answer (`RAG_REPAIR_ANSWERS=false`; the evaluated behaviour in [prompt-eval-report.md](prompt-eval-report.md) uses `true`).

At startup the backend loads both models and reads the chat's fixed prompt start once (`MODEL_WARMUP`), so the first question is not slower. Each question logs its timing, for example:

```text
INFO:     services.rag.chain: RAG retrieval: retrieved=3 kept=3 best=0.5186 scores=... articles=... embed_ms=157 retrieve_ms=15
INFO:     services.rag.fast: RAG answer: status=answered claims=3 ... first_claim_ms=16643 llm_ms=25648 stopped_early=True
```

On a CPU-only machine (any Intel Mac: Ollama uses the GPU only on Apple Silicon), expect about 15 s to the first sentence and 25–30 s per answer. For answers in seconds, run Ollama on a machine with an NVIDIA GPU or Apple Silicon and point `LLM_API_BASE` at it (for example through an SSH tunnel), keeping `EMBEDDING_API_BASE=http://localhost:11434` for the embedder.

## How the intake agent works

The model only reads the client's messages and extracts fields; the code chooses and asks the next question in plain Egyptian Arabic. Every extracted value must be supported by the client's own words that turn (`services/intake/grounding.py`), so the model cannot invent a city, a budget or a date. Intake ends when every field is answered or declined, when the client says they are done, after `INTAKE_MAX_QUESTIONS` questions, or after `INTAKE_ABANDON_AFTER_HOURS` without activity. The client then reviews and approves the summary before it is sent to a lawyer. The full description, how it is tested and its known limits are in [intake-agent.md](intake-agent.md).

## Request flow

1. The client asks the legal assistant, then presses «طلب محامٍ» and answers the intake agent.
2. The client reviews and approves the case summary and sends it to one lawyer. Before sending, the client is told that the lawyer sees their name and email once the request is accepted.
3. The lawyer sees the request in the inbox (`/lawyer/requests`) with the approved summary only, never the chat or the intake transcript, and accepts or declines it (with a reason shown to the client).
4. Accepting opens a case (`/lawyer/cases`): the client's name and email, the summary, and private notes that save automatically.
5. Both sides see the request's activity log, by role only. The client never sees the lawyer's note edits, and the lawyer does not see the client's name before accepting.

## Online model (OpenAI)

`LLM_PROVIDER=openai` with `OPENAI_API_KEY`, `LLM_PRICES` and `LLM_MONTHLY_BUDGET_USD` switches the assistant, the intake agent and case preparation to OpenAI. The model is a setting (`OPENAI_MODEL`, default `gpt-6-luna`): OpenAI retires models, and `gpt-4o-mini` stops on [14 January 2027](https://developers.openai.com/api/docs/deprecations). JSON schemas are sent non-strict, because OpenAI's strict mode refuses optional fields; every reply is validated by our own code either way. Client text must never leave unredacted: every OpenAI call passes through one outbound filter (`services/llm/outbound.py`, filled in by SCRUM-483). Until a filter is registered the app refuses to start with `openai`, unless `LLM_ALLOW_UNREDACTED=true` (development only). Failures (timeout, rate limit, server error) are retried within `OPENAI_TOTAL_DEADLINE_SECONDS` (60 s), then shown as a short Arabic message; the raw error never reaches the client. `/llm/health` and `/llm/trial*` are for admins only.

Embeddings stay on Ollama unless `EMBEDDING_PROVIDER=openai`. The question then goes through the same outbound filter before it is embedded; the articles are published law and are sent as they are. Vectors of different models can't be compared, so re-embed the law right after switching (or switching back), from `backend/`, with `DATABASE_URL`, `EMBEDDING_PROVIDER` and `OPENAI_API_KEY` set in that shell:

```sh
uv run python -m scripts.load_corpus data/laws/labor-14-2025.jsonl --replace
```

It embeds everything first, then swaps the articles in one transaction: all law articles that are not in the given files are removed, and a failure keeps the old ones. Law 14/2025 is 311 articles, about 100,000 tokens. Then restart the backend, run `scripts.measure_retrieval` and set `RETRIEVAL_MIN_SCORE` from its result: 0.43 was measured with the Ollama model. Embedding calls are not counted by the spending guard; a question costs a tiny fraction of its answer.

## Falling back to the local model (SCRUM-487)

With `LLM_PROVIDER=openai` and `LLM_FALLBACK_PROVIDER=local`, the local model (`LLM_MODEL` at `LLM_API_BASE`, the usual local settings) answers when OpenAI can't, for the chat (both endpoints), the intake agent and the case summary. If the local model is unreachable at startup the backend only logs a warning. Because the local model gets the client's unredacted text, `LLM_API_BASE` must be `localhost` or a loopback or private IP address (a hostname is not trusted, since it could resolve anywhere): otherwise the backend refuses to start. Code: `services/llm/fallback.py`.

| OpenAI failure | Falls back? |
|---|---|
| Unavailable, HTTP 5xx, network error | yes |
| A response that isn't JSON, has no answer, or was cut short | yes |
| Timeout, or the total deadline (`OPENAI_TOTAL_DEADLINE_SECONDS`) | yes |
| Rate limited (HTTP 429) | yes |
| The team's monthly budget is used up (`budget_exceeded`) | yes |
| The outbound filter blocked the call (redaction failed) | yes, not counted by the breaker |
| Rejected key (401/403), unknown model (404), no price: configuration (logged as an error) | yes |
| The user's daily limit (`user_limit_reached`) | no, 429 as before |
| No credits left (`credits_exhausted`) | no, 402 before any model call |
| Invalid request (HTTP 400/422), our own validation of the answer | no |

The local model gets the client's original text: redaction happens inside the OpenAI provider, so placeholders never reach it. A streamed answer falls back only if OpenAI fails before its first piece; after that the answer fails, never mixing two models: the final `reply` is `temporarily_unavailable` and replaces any sentences already shown, nothing of them is saved or cached, and the credit is given back. A stream is complete only if it ends with `[DONE]` or a finish reason (OpenAI and Ollama send both); one that just stops, holds an error, or has a line that can't be read is a failure. That failure still counts against OpenAI in the circuit breaker, and a streamed answer counts as a success only once it ends, so an OpenAI that keeps dropping answers partway still hands the next ones to the local model. Each attempt has its own `llm_usage` row (OpenAI's failure, then the local call at cost 0). The monthly cap doesn't refuse a request up front when the fallback is on; the user's daily limit still does.

**Circuit breaker** (in memory, one per backend process; restarting resets it): after `LLM_FALLBACK_FAILURE_THRESHOLD` (3) consecutive OpenAI failures within `LLM_FALLBACK_FAILURE_WINDOW_SECONDS` (60 s), OpenAI is skipped for `LLM_FALLBACK_COOLDOWN_SECONDS` (60 s); then one call probes it (the rest keep using the local model). A success closes the breaker, a failure opens it again. `budget_exceeded` opens it at once; each probe is refused by the spending guard before anything is sent, so it stays open until the Cairo month ends or the budget is raised. Each fallback and each breaker change is logged (no user text).

**For the frontend:** an answer from the local model is a real answer (it costs one credit like any other) with:

| Response | `degraded` | `notice_ar` |
|---|---|---|
| `POST /client/chat` | top level, next to `credits_remaining` | the line to show, else `null` |
| `POST /client/chat/stream`, `started` event | `true` only when OpenAI is already being skipped (known before answering) | as above |
| `POST /client/chat/stream`, `reply` event | whether this answer came from the local model (the one to trust) | as above |
| `POST /client/intakes/{id}/turns` | top level (the turn, and the case summary when the intake ends) | as above |

Answers from the fallback are never saved in the answer cache (it is keyed by the primary model, so a saved local answer would come back after OpenAI recovers, without `degraded`).

The admin diagnostics never hide an OpenAI outage behind the fallback: `GET /llm/health` reports OpenAI's own health in `healthy`, with the local model's in `fallback`, and `/llm/trial*` always call OpenAI, so a failure there is shown as one.

`degraded` is `false` and `notice_ar` `null` for a normal answer (other intake endpoints always return `false`). The notice reads «المساعد يعمل حالياً بنموذج محلي، وقد تكون الإجابات أبطأ من المعتاد.»

## Evaluating the intake agent

`backend/scripts/eval_intake.py` (SCRUM-429) replays the client turns of `backend/data/eval/intake_test_set.jsonl` through the real intake agent, summary and summary checks, then scores required-field completeness, factual preservation, unsupported-information rate and flag precision/recall. The exact rules are in the script's docstring. Calls are metered as purpose `eval`. With `openai` they go through the same redaction filter as the app, and the spend is recorded in the database's usage ledger. Run from `backend/`; it writes `predictions.jsonl` and `results.json` and prints a Markdown table. The exit code is 0 even when scores are low, and 2 for invalid input.

```bash
LLM_PROVIDER=mock uv run python scripts/eval_intake.py --out eval_out/mock     # pipeline check, numbers meaningless
LLM_PROVIDER=local LLM_MODEL=qwen2.5:7b uv run python scripts/eval_intake.py --out eval_out/local
LLM_PROVIDER=openai uv run python scripts/eval_intake.py --out eval_out/openai  # needs OPENAI_*, LLM_PRICES, budget, DB
uv run python scripts/eval_intake.py --mode score --predictions eval_out/local/predictions.jsonl --out eval_out/rescored
```

Add `--judge` to also ask the configured model whether free-text values state the same fact; its result is reported separately.

## Known limitations

See the "Known limits" of each feature in [ai-features.md](ai-features.md).
