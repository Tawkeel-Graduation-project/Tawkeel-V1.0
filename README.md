# Tawkeel (توكيل)

**An Arabic-first legal assistant and lawyer-matching platform for Egypt.** Clients ask legal questions and get answers that cite the actual law articles; when they need a lawyer, an AI agent turns their story into a clear case summary that they approve and send to a lawyer of their choice. Lawyers receive the summary, accept or decline, and manage the case. All AI runs on a local model.

| | |
|---|---|
| ![Landing page](docs/screenshots/landing.png) | ![Legal assistant answering with cited articles](docs/screenshots/assistant.png) |
| Landing page | Legal assistant with cited articles |
| ![Intake agent asking the client questions](docs/screenshots/intake.png) | ![Case summary review before sending](docs/screenshots/summary.png) |
| Intake agent | Summary review before sending |
| ![Lawyer request page with accept and decline](docs/screenshots/lawyer-request.png) | ![Case page with private notes and activity log](docs/screenshots/case.png) |
| Lawyer: accept or decline | Lawyer: case, notes and activity log |

## Features

**For clients**
- Legal assistant that answers from Egyptian labour-law articles, sentence by sentence, with each article one click away; says so when it has no reliable source.
- "Request a lawyer": an intake agent asks short, plain-Egyptian questions and never invents details the client didn't give.
- Review and edit the case summary, choose a lawyer, and follow the request's status and activity log.

**For lawyers**
- Inbox of requests showing only the summary the client approved.
- Accept, or decline with a reason the client sees.
- Case page with the client's contact, private notes that save automatically, and the activity log.

**Privacy by design**
- The lawyer never sees the client's chat or intake transcript, and sees the client's name and email only after accepting.
- The client never sees the lawyer's private notes or their edits.
- Models run locally (Ollama); no client text is sent to an online AI service.

## Tech stack

FastAPI · PostgreSQL + pgvector · SQLAlchemy · Next.js 16 · React 19 · Tailwind CSS · Ollama (`qwen2.5` for answers, `snowflake-arctic-embed2` for search).

## Quick start

Requires Python 3.12 with [uv](https://docs.astral.sh/uv/), Node.js 20+, Docker, and [Ollama](https://ollama.com/download). Full instructions: [docs/setup.md](docs/setup.md).

```sh
cp .env.example .env          # then fill in the placeholders (see docs/setup.md)
docker compose up -d db
ollama pull qwen2.5:3b
ollama pull snowflake-arctic-embed2

cd backend
uv sync --locked
set -a; . ../.env; set +a
export PYTHONPATH=..
uv run alembic upgrade head
ALLOW_DEV_SEED=1 uv run python -m scripts.seed   # local development accounts
uv run python -m scripts.load_corpus   # labour-law articles, once
uv run uvicorn app.main:app --reload --reload-dir . --reload-dir ../services
```

In a second terminal:

```sh
cd frontend
echo 'NEXT_PUBLIC_API_URL=http://localhost:8000' > .env.local
npm install
npm run dev
```

Open [http://localhost:3000](http://localhost:3000). The local development accounts from the seed script use the password `Demo12345!` (for example `mariam.client@tawkeel.test` and `manal_anwer.lawyer@tawkeel.test`). On a deployed database use `scripts.seed --demo` instead: see [docs/demo-scenario.md](docs/demo-scenario.md).

## Repository layout

```text
backend/    FastAPI app, migrations, scripts, tests
services/   Shared Python packages: llm, rag, intake, requests, audit, security, workflows
frontend/   Next.js app (client portal, lawyer workspace, landing page)
docs/       Setup, configuration and design documents, evaluation reports
```

## Documentation

| Document | What's in it |
|---|---|
| [docs/setup.md](docs/setup.md) | Running locally, the local AI, tests and lint, troubleshooting |
| [docs/configuration.md](docs/configuration.md) | Every environment setting and its default |
| [docs/ai-features.md](docs/ai-features.md) | Each core AI feature: what it does, how it is tested, known limits |
| [docs/ai.md](docs/ai.md) | Running, tuning and evaluating the legal assistant and the intake agent |
| [docs/api-versioning.md](docs/api-versioning.md) | The `/v1` API paths, the deprecated unversioned ones and how to switch |
| [docs/auth.md](docs/auth.md) | Authentication API, tokens, login rate limiting |
| [docs/demo-scenario.md](docs/demo-scenario.md) | The January demo: script, accounts, reset command, pre-demo checklist |
| [docs/integration-plan.md](docs/integration-plan.md) | End-to-end flow from question to case, deployment settings, frontend–backend contract tests |
| [docs/embedding-model-comparison.md](docs/embedding-model-comparison.md) | Choice of the Arabic embedding model |
| [docs/prompt-eval-report.md](docs/prompt-eval-report.md) | Evaluation of the legal answer prompt |
| [docs/meetings.md](docs/meetings.md) | Booking and cancelling meetings: rules, API and errors, what to check before deploying |
| [docs/monitoring.md](docs/monitoring.md) | Error tracking, uptime checks and alerts |
| [docs/backups.md](docs/backups.md) | Encrypted backups, the restore runbook, keys and the restore drill |
| [docs/analytics.md](docs/analytics.md) | Usage counts: what each one means, the queries, their limits |
| [docs/security-design.md](docs/security-design.md) | Security design and trust boundaries |

## Status

Graduation project, in development. Known limitations: the law corpus is Labour Law No. 12 of 2003, which was replaced by Law No. 14 of 2025; on a CPU-only machine an answer takes 25–30 seconds; uploaded documents are not stored yet. See [docs/ai-features.md](docs/ai-features.md).
