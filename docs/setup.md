# Setup and development

Everything needed to run Tawkeel locally. Back to the [README](../README.md).

## Prerequisites

- Python 3.12, managed through `backend/.python-version` and uv.
- [uv](https://docs.astral.sh/uv/getting-started/installation/) for dependency and command management.
- Node.js (v20+ or v22) and npm for the frontend.
- Docker Engine and Docker Compose v2 for PostgreSQL and the containerized app.
- [Ollama](https://ollama.com/download) for the legal assistant and the intake agent (see [Local AI](#local-ai-legal-assistant-and-intake-agent) below). Without it the app still runs with `LLM_PROVIDER=mock`.

## Configure and run locally

Copy the example environment file and replace its placeholders. Set `APP_ENV` (usually `development`) and `LOG_LEVEL` (usually `INFO`), then choose `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, and `POSTGRES_PORT`. Set `DATABASE_URL` to use the same database, user, password, and port, with host `localhost`. Use a URL-safe PostgreSQL password. Replace `JWT_SECRET_KEY` with a generated key; it must contain at least 32 characters, at least 8 distinct characters, and no leading or trailing whitespace. Placeholder values are rejected. `ACCESS_TOKEN_EXPIRE_MINUTES` can stay at its default of 30.

For commands run on the host, `.env`'s `DATABASE_URL` uses `localhost` and the port in `POSTGRES_PORT`. When Compose starts the app container, it overrides that URL to use the `db` service hostname and PostgreSQL's internal port 5432.

```sh
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Start PostgreSQL, apply migrations, optionally seed demo accounts, then run the API from `backend/`:

```sh
docker compose up -d db
cd backend
uv sync --locked
set -a; . ../.env; set +a
export PYTHONPATH=..
uv run alembic upgrade head
uv run python -m scripts.seed
uv run uvicorn app.main:app --reload --reload-dir . --reload-dir ../services
```

`--reload-dir ../services` makes the server reload when the shared `services/` code changes too (by default it only watches `backend/`). Every new terminal needs the `set -a …` and `export PYTHONPATH=..` lines again.

Run `set -a; . ../.env; set +a` in the same shell after changing to `backend/`. It works in bash and zsh, exports the assignments, and ignores the comments and blank lines in `.env`. Alembic and the seed script read `DATABASE_URL` from the shell environment only; they do not load `.env` themselves. `export PYTHONPATH=..` puts the repository root on the import path, because the app, the seed script and the models import the shared `services/` package that sits next to `backend/` (the Docker image sets `PYTHONPATH=/app` for the same reason).

The seed command is for development only. It creates synthetic client, lawyer, and admin accounts with `.test` email addresses. Login accepts these reserved addresses; registration still validates email addresses with `EmailStr`.

Check health from another terminal:

```sh
curl -f http://localhost:8000/health
curl http://localhost:8000/health/ready
curl -I http://localhost:8000/health/ready   # only the status code
```

`/health` only says the process is up; use it for a host's health check. `GET /v1/admin/health/ready`, signed in as an admin, tries what a legal answer needs right now and says `ok`, `failed` or `skipped` for `database`, `migrations`, `law_articles`, `embeddings` and `llm`; a result is reused for 30 seconds. The reason for a failure is only in the backend log. It can take about a minute when Ollama has to load the embedding model.

The backend also runs these checks by itself, when it starts and then every `READINESS_INTERVAL_SECONDS` (60), one run at a time. One brief `429` or `5xx` from OpenAI is tried again within the same run. No login is needed, so it keeps working when the login's database is down. With OpenAI embeddings each run embeds one word, which is a real (very small) call: raise the interval to make fewer, for example on Render's free tier.

`/health/ready` is public, so a request **never runs a check**: it repeats the last result in that backend process as `ready` (200) or `not_ready` (503), with the time of that check in `checked_at`. It is `not_ready` with `checked_at: null` until the first run ends, and also when the last result is older than three intervals (180 seconds by default), because the timer then no longer works. `HEAD /health/ready` gives the same status code without a body, for uptime monitors.

`llm` is `ok` with the mock provider too; with a local model it needs the configured model to be listed by the server (`/v1/models`). With OpenAI it reads the configured model (`GET /v1/models/{model}`), which a restricted key may only do with the **Models: Read** permission; without it OpenAI answers `403` and `llm` is `skipped`: not verified, never `ok`, and it doesn't make the app `not_ready` (the log says so). Any other `403`, such as an unsupported country, is `failed`. `migrations` compares the database with the migration files in the image; if they are missing it is `skipped`, or `failed` with `APP_ENV=production`. The checks do not cover the spending limit, or whether the articles were embedded with the current model.

Run the frontend in a separate terminal:

```sh
cd frontend
npm install
npm run dev
```

The frontend talks to the backend only when `frontend/.env.local` sets the API URL; without it, it runs in **practice mode** (browser-only mock data, nothing is sent to the server):

```sh
echo 'NEXT_PUBLIC_API_URL=http://localhost:8000' > frontend/.env.local
```

Restart `npm run dev` after changing it. (The API is also served under `/v1`; the frontend moves there after the demo, see [api-versioning.md](api-versioning.md).) Visit [http://localhost:3000](http://localhost:3000) for the landing page and the application, and [http://localhost:3000/ui](http://localhost:3000/ui) for the shared UI component catalog.

To run the app in Compose instead of uvicorn, first apply migrations from `backend/` as above, stop the local uvicorn process, and start the app service from the repository root:

```sh
docker compose up --build -d app
curl -f http://localhost:8000/health
docker compose down
```

Compose stores PostgreSQL data in the named `postgres_data` volume. `docker compose down` preserves it; `docker compose down --volumes` deletes it.

## Database migrations and seed data

Run Alembic from `backend/`, where `alembic.ini` and the application package are located:

```sh
cd backend
set -a; . ../.env; set +a
export PYTHONPATH=..
uv run alembic upgrade head
uv run python -m scripts.seed
```

The seed script is idempotent for existing users and should only be used with a development database. As in the setup steps above, load `.env` into the shell before running either command; Alembic and the seed script read `DATABASE_URL` from the shell environment only.

## Local AI: legal assistant and intake agent

The legal assistant (`/client/assistant`) and the intake agent ("طلب محامٍ") use a local model through Ollama. Ollama also serves the embedding model that finds the law articles.

### 1. Install Ollama and the models

Install the Ollama **app** from [ollama.com/download](https://ollama.com/download) (on Intel Macs, `brew install ollama` builds from source and can take hours). Then:

```sh
ollama pull qwen2.5:3b
ollama pull snowflake-arctic-embed2
```

`qwen2.5:3b` is the development model; `qwen2.5:7b` gives better Arabic and is used for evaluation and demos when there is a GPU. Keep models loaded between questions (macOS; restart Ollama afterwards):

```sh
launchctl setenv OLLAMA_KEEP_ALIVE 1h
```

### 2. Configure `.env`

```sh
LLM_PROVIDER=ollama
LLM_MODEL=qwen2.5:3b
LLM_API_BASE=http://localhost:11434
```

The other AI settings have working defaults; see [configuration.md](configuration.md) and the comments in `.env.example`.

### 3. Load the labour-law corpus (once)

From `backend/`, with the database up, migrated, and the shell set up as above:

```sh
uv run python -m scripts.load_corpus
```

It embeds and stores the 208 articles of Labour Law No. 12 of 2003 (`backend/data/labor_law.jsonl`) and skips articles already loaded. Note: that law was replaced by Labour Law No. 14 of 2025 (in force since 1 September 2025); pass its file to load it (`data/laws/labor-14-2025.jsonl`). After changing the embedding model, add `--replace` ([ai.md](ai.md#online-model-openai)).

### 4. Optional: prepare the suggested questions

```sh
uv run python -m scripts.warm_answer_cache
```

Answers the chat's suggested questions once and saves them in `backend/.cache/rag_answers.json` (git-ignored), so clicking them answers at once. Run it before starting the backend; saved answers are reused only for the same question, the same articles, the same model and the same chat rules.

## Tests and lint

Unit tests do not require PostgreSQL. Database integration tests require a migrated, disposable database selected by `TEST_DATABASE_URL`; use a separate database such as `tawkeel_test`, never a database containing development data.

```sh
cd backend
uv run pytest -q
uv run ruff check --config pyproject.toml . ../services
uv run ruff format --check --config pyproject.toml . ../services
```

With a test database available, migrate it and set the test URL before running pytest:

```sh
docker compose exec db sh -c 'createdb -U "$POSTGRES_USER" tawkeel_test'
cd backend
set -a
. ../.env
set +a
export TEST_DATABASE_URL="postgresql://${POSTGRES_USER}:${POSTGRES_PASSWORD}@localhost:${POSTGRES_PORT}/tawkeel_test"
export DATABASE_URL="$TEST_DATABASE_URL"
uv run alembic upgrade head
uv run pytest -q
```

When `TEST_DATABASE_URL` is unset, the integration module reports an explicit skip locally. In CI (`CI=true`), the same missing setting fails the test run.

## Frontend application

The frontend is an Arabic-first (RTL) web application built with **Next.js 16 (App Router)**, **React 19**, **TypeScript**, and **Tailwind CSS v4**:

- **Arabic-first RTL Design:** Native RTL layout (`<html lang="ar" dir="rtl">`) built strictly with logical Tailwind utility classes (`ms-/me-`, `ps-/pe-`, `start-/end-`, `border-s/e`, `text-start`).
- **Self-hosted Typography:** IBM Plex Sans Arabic font is self-hosted via `@fontsource/ibm-plex-sans-arabic` for zero external Google Font requests, ensuring full offline reliability.
- **Landing Page (`/`):** Public page for signed-out visitors that presents Tawkeel to clients and lawyers; signed-in users go straight to their home. Its lawyer sign-up link opens `/register?role=lawyer` with the lawyer account type selected.
- **Visual Style:** A single teal accent on cool neutral colours, a light sidebar, and a split-screen sign-in; theme tokens live in `src/app/globals.css`.
- **Portals & Navigation:**
  - **Client Portal (`/client`):** Legal assistant with cited answers, lawyer request and intake, summary review, request status and activity log, document upload (interface only for now), and profile.
  - **Lawyer Workspace (`/lawyer`):** Request inbox with accept/decline, cases with private notes and activity log, schedule, legal research, and profile.
  - **AppShell (`src/components/shell/`):** Unified responsive layout with role-based navigation, desktop sidebar, and mobile drawer.
- **Authentication Screens (`/login`, `/register`):** RTL auth layouts with full Egyptian mobile number (`01xxxxxxxxx`) and email validation, password strength feedback, and terms/privacy agreements.
- **Shared Design System (`src/components/ui/`):** Buttons, text fields, password fields, badges, alerts, cards, directional icons, and async error/loading skeletons. Browse live at `/ui`.

### Frontend development scripts

```sh
cd frontend
npm install
npm run dev        # Starts Next.js dev server at http://localhost:3000
npm run build      # Creates production build
npm start          # Runs production server
npm run lint       # Runs ESLint checks
npm test           # Runs the Vitest unit tests (src/**/*.test.ts)
```

CI runs `npm ci`, `npm run lint`, `npm test` and `npm run build` for every pull request (the `frontend` job in `.github/workflows/ci.yml`).

## Defaults adopted in SCRUM-293 (pending backend-owner confirmation)

These are task-authorized setup defaults, not final team decisions:

- Python 3.12 and FastAPI for the backend.
- uv for dependency management and execution; `backend/uv.lock` is committed and pins the resolved environment.
- Runtime dependency lower bounds live in `backend/pyproject.toml`; update exact resolutions with `uv lock` and review the lockfile.
- Docker Compose runs the app and PostgreSQL services.
- pytest for tests, Ruff for linting and formatting, and GitHub Actions for CI based on the existing GitHub remote.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `ModuleNotFoundError: No module named 'services'` | Run `export PYTHONPATH=..` in `backend/` (needed in every new terminal). |
| `connection to server at "127.0.0.1", port 5432 failed: Connection refused` | The database is not running: start Docker Desktop, then `docker compose up -d db` from the repository root. |
| The frontend shows practice data or never reaches the API | Check `frontend/.env.local` has `NEXT_PUBLIC_API_URL=http://localhost:8000`, then restart `npm run dev`. |
| The legal assistant says it is temporarily unavailable | Ollama is not running or a model is missing: open the Ollama app and `ollama pull` both models. |
| No `RAG answer:` lines in the backend terminal | Set `LOG_LEVEL=INFO` in `.env` and restart the backend. |
| `/opt/homebrew/bin/brew: no such file` when a terminal opens | Leftover Homebrew lines in `~/.zprofile` on an Intel Mac; harmless, or remove them. |
