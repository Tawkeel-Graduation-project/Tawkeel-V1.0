# AI features

How the legal assistant and the intake agent work. Installation is in [setup.md](setup.md#local-ai-legal-assistant-and-intake-agent). Back to the [README](../README.md).

## How the legal assistant answers

1. The question is embedded and the 3 closest articles are found (`RAG_CHAT_TOP_K`).
2. If the closest article's confidence (cosine similarity) is below `RETRIEVAL_MIN_SCORE` (0.40), it answers "no reliable source" without calling the model. The value was calibrated with `uv run python -m scripts.measure_retrieval` (answerable questions scored 0.43–0.63, unrelated ones 0.22–0.43); re-run it after changing the corpus or the embedder. You can pass your own questions: `uv run python -m scripts.measure_retrieval "سؤال"`.
3. The model reads the parts of each article closest to the question (`RAG_CHAT_SOURCE_CHARS`) and writes at most 3 sentences (`RAG_CHAT_MAX_CLAIMS`). `POST /client/chat/stream` sends each sentence as soon as it is written and checked against the articles, then the final reply with citations.
4. Sentences citing a wrong article are marked «غير موثّقة» instead of regenerating the whole answer (`RAG_REPAIR_ANSWERS=false`; the evaluated behaviour in [prompt-eval-report.md](prompt-eval-report.md) uses `true`).

At startup the backend loads both models and reads the chat's fixed prompt start once (`MODEL_WARMUP`), so the first question is not slower. Each question logs its timing, for example:

```text
INFO:     services.rag.chain: RAG retrieval: retrieved=3 kept=3 best=0.5186 scores=... articles=... embed_ms=157 retrieve_ms=15
INFO:     services.rag.fast: RAG answer: status=answered claims=3 ... first_claim_ms=16643 llm_ms=25648 stopped_early=True
```

On a CPU-only machine (any Intel Mac: Ollama uses the GPU only on Apple Silicon), expect about 15 s to the first sentence and 25–30 s per answer. For answers in seconds, run Ollama on a machine with an NVIDIA GPU or Apple Silicon and point `LLM_API_BASE` at it (for example through an SSH tunnel), keeping `EMBEDDING_API_BASE=http://localhost:11434` for the embedder.

## How the intake agent works

The model only reads the client's messages and extracts fields; the code chooses and asks the next question in plain Egyptian Arabic. Every extracted value must be supported by the client's own words that turn (`services/intake/grounding.py`), so the model cannot invent a city, a budget or a date. Intake ends when every field is answered or declined, when the client says they are done, after `INTAKE_MAX_QUESTIONS` questions, or after `INTAKE_ABANDON_AFTER_HOURS` without activity. The client then reviews and approves the summary before it is sent to a lawyer.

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

It embeds everything first, then swaps the articles in one transaction: all law articles that are not in the given files are removed, and a failure keeps the old ones. Law 14/2025 is 311 articles, about 100,000 tokens. Then restart the backend, run `scripts.measure_retrieval` and set `RETRIEVAL_MIN_SCORE` from its result: 0.40 was measured with the Ollama model. Embedding calls are not counted by the spending guard; a question costs a tiny fraction of its answer.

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

The corpus is Labour Law No. 12 of 2003 (replaced by Law No. 14 of 2025); a CPU-only machine answers in 25–30 s; the small 3B model sometimes refuses questions the articles do answer; uploaded documents are not stored or read yet (SCRUM-270); and sending client text to an online model needs redaction (SCRUM-483) and a legal review under Egypt's Personal Data Protection Law, so production runs locally.
