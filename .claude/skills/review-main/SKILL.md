---
name: review-main
description: 'Audit of Tawkeel''s main branch: lint/type/test, dependency scan, smoke test, project code rules and finished GitHub issues, reported as a triage table with owners; also fixes cards and issues on the Tawkeel Board whose status is behind merged work. Use when a developer types /review-main.'
disable-model-invocation: true
---

# Review main

`/review-main` reviews the code on `origin/main` of `Tawkeel-Graduation-project/Tawkeel-V1.0` and writes **one report**: a table of every issue found, what is wrong, why it is wrong, and who it belongs to. The team lead reviews the table and decides which rows become bug tickets.

Options:
- `/review-main` — everything, but only the code that changed since the last report (see step 1). The first run, with no earlier report, is a full run.
- `/review-main full` — review all of main, even if there is an earlier report.
- `/review-main sprint <n>` — only finished tickets from Sprint <n> on the board (code checks still run on all of main).
- `/review-main area <frontend|backend|agent|security|ocr>` — limit the review to one area.

Write in simple, plain English.

## Hard rules

GitHub is the only place tickets live. The team stopped using Jira, so never read from it or write to it. Issues moved from Jira keep `SCRUM-<n>:` in the title for history.

This skill reports; people decide. It makes **one kind of change without asking**: it moves a late status forward on the board (step 7). Everything else needs the team lead's approval first, and it must never:
- create issues (bug tickets included) without approval;
- move a status backward, reopen an issue, or edit an issue's title, body, assignee, labels, sprint or parent;
- close an issue, except in the cases step 7 allows;
- delete anything;
- change, commit or push code, or switch the developer's current branch;
- "fix" any code issue it finds.

Every row in the report must point to real code (a `file:line` on the reviewed commit) or a real ticket. No guesses dressed as findings: if you are not sure, say so in the Confidence column.

## 1. Pin what you review

```bash
git fetch origin
SHA=$(git rev-parse --short origin/main)
git worktree add --detach ../tawkeel-review-$SHA origin/main
```

Work only inside that worktree, so the developer's branch and uncommitted work are untouched. Write the SHA and date at the top of the report. Remove the worktree at the end (`git worktree remove`).

**Incremental runs.** Look for the newest `docs/reviews/main-review-*.md`. If there is one (and `full` was not given), read its SHA as `LAST`:
- review only the files in `git diff --name-only $LAST..$SHA` in step 3, plus the files those changes call into;
- check only issues closed since that report's date in step 4, plus finished tickets whose files changed;
- the checks in step 2 always run on all of main (they are fast and catch knock-on breaks);
- re-check every **open** row from the last report on the new SHA, and mark each one **Fixed**, **Still open** or **Moved** (same issue, new line). New findings are marked **New**.

If `LAST` is not an ancestor of `origin/main` (history was rewritten), do a full run and say so.

## 2. Run the standard checks

Run the same checks as CI, plus the frontend ones. Record each failure as a finding (one row per real problem, not one per line of output; group the same rule in the same file).

Backend and services (from `backend/`):
- `uv lock --check`
- `uv run ruff check --config pyproject.toml . ../services`
- `uv run ruff format --check --config pyproject.toml . ../services`
- `uv run pytest -q` — only if `TEST_DATABASE_URL` points to a test database; otherwise write "tests not run: no test database" in the report header. Never point tests at a real database.

Frontend (from `frontend/`, after `npm ci` if `node_modules` is missing):
- `npx eslint .`
- `npx tsc --noEmit`
- `npx vitest run`

Dependency vulnerabilities:
- backend: `uvx pip-audit` against the locked dependencies (`uv export --format requirements-txt --no-hashes > /tmp/req.txt`, then `uvx pip-audit -r /tmp/req.txt`);
- frontend: `npm audit --omit=dev --json`.
One row per vulnerable package, with the fixed version if there is one. Severity: Critical/High as the advisory says, dev-only tools Low. Type is **Dependency**, suggested owner Mostafa (security).

Smoke test of the running app:
- start the stack from the worktree under its own name so it can't touch the developer's containers: `docker compose -p tawkeel-review up -d --build`. Use the values from `.env.example` with a throwaway test database; **never** use the real `.env`, real keys or real data;
- wait for the services to be healthy, then call each service's health endpoint (find them in the code and `docker-compose.yml`);
- check that migrations ran (`alembic current` equals `alembic heads`);
- send one fake case text with a made-up name, national ID and phone number to the **redaction** step only, and check that none of them come out. Do not call the real LLM or spend credits;
- shut down only what you started: `docker compose -p tawkeel-review down -v`.
Each failure is a row (Type **Smoke test**, Severity at least High; a redaction leak is Critical). If Docker is not available, say so in the header.

If a tool is missing or a check cannot run, say so in the report header. Do not skip silently.

## 3. Review the code against the project's rules

Read the rules first: `frontend/AGENTS.md`, `context.md`, and in `docs/`: `security-design.md`, `security-trust-boundaries.md`, `ai.md`, `auth.md`, `configuration.md`, `integration-plan.md`. Project rules win over general advice.

Then review the code by area. Run the areas in parallel with one subagent each, giving each its folders and the rules above:

| Area | Folders |
|---|---|
| frontend | `frontend/src` |
| backend | `backend/app`, `backend/alembic` |
| agent | the agent / LLM code in `backend/app` and `services/` |
| security | whole repo, with `docs/security-*.md` |
| ocr | the OCR service in `services/` |

What to look for:
- **Security:** secrets or keys in code; missing auth or role checks (client / lawyer / admin); users able to see other users' data; client case text reaching the LLM **before redaction**; missing rate limits or budget limits; unsafe input handling (SQL, file uploads, prompt injection); personal data in logs.
- **Correctness:** bugs, unhandled errors, wrong request states or approval gates, race conditions, broken migrations, dead or unreachable code.
- **AI output:** LLM output used without validation; missing fallbacks when the model fails or times out.
- **Tests:** business rules, permissions, ownership, limits, redaction and AI output validation that have **no tests** (these are required by the team's rules).
- **Standards:** clear names, no copy-pasted logic, no leftover debug code or TODOs hiding real gaps, config in env vars not in code.

Skip pure style that the linters already allow.

## 4. Check every Done ticket against main

Use `gh` (run `gh auth status` first).

1. Get the finished tickets: `gh issue list --state closed --limit 1000 --json number,title,body,labels,assignees,stateReason,closedAt,closedByPullRequestsReferences`. Keep only `stateReason` = `COMPLETED`, so dropped and duplicate issues are skipped. Skip Epics. Apply the sprint or area label if an option was given.
2. For each ticket read the title, body, **"Done when" / acceptance criteria**, and the parent story (`gh api repos/Tawkeel-Graduation-project/Tawkeel-V1.0/issues/<issue>/parent`) with its PRD id if any (PRD: `documents/Tawkeel PRD v0.4.md`).
3. Find its code: the pull requests that closed it, the merged ones that say `Part of #<issue>` (`gh pr list --state merged --search "\"Part of #<issue>\" in:body"`), plus `git log origin/main --oneline -E --grep "#<issue>([^0-9]|$)"`, plus `-E --grep "SCRUM-<n>([^0-9]|$)"` when the title has an old key. Then read the files those changes touched, as they are now on main. Check that each pull request was merged into `main`; one merged into another branch never reached it.
4. Check each acceptance criterion against the code on main:
   - **Met** — the code does it (and has a test where the rules require one).
   - **Partly met** — some of it is missing.
   - **Not met** — the code doesn't do it, or a later change broke it.
   - **Can't tell** — no commits or pull requests mention the ticket, or it can't be checked from code (e.g. "agreed with a lawyer"). List these separately; they are not bugs.
   Only Partly met and Not met become rows in the issue table.

Batch the tickets about 10 per subagent and run them in parallel. Give each subagent the ticket text, the commit list and the worktree path.

## 5. Work out who each issue belongs to

Fill two columns:

**Introduced by** — from `git blame` on the faulty lines (or, for a Done-ticket gap, the assignee of that issue). Map git names to people:

| Person | Git identities |
|---|---|
| Noura | Noura, noura, Noura Shousha, nrshousha |
| Mahmoud | Mahmoud (star7ana), mahmoud375 |
| Mostafa | Mostafa, MostafaElgamal78 |
| Manal | Manal Anwer, moonal2005, the-ever-shining-manal |
| Esraa | Esraa Alaa El-Din, basicesraa |

If a new identity appears, show it as-is and flag it in the report.

**Suggested owner** — by area, the team's assignment rule:
- frontend and agents → Noura
- security → Mostafa
- OCR → Esraa and Manal
- backend → Mahmoud and Manal

If an issue fits no rule, write **"Unassigned — needs a decision"**. Don't guess.

## 6. Verify and de-duplicate

Before writing the report:
- Re-open the code for every finding and confirm it is real on the pinned commit. Drop anything you can't confirm, or mark it Low confidence.
- Merge duplicates (the same root cause found by two areas = one row).
- Search the open bugs: `gh issue list --state open --label bug --limit 500 --json number,title,body`. If a finding is already ticketed, put the issue number in **Existing ticket** so nobody files it twice.

## 7. Check the board (the one change made without asking)

Board: org Project #1 "Tawkeel Board". Run `gh auth status` first; if the `project` scope is missing, stop this step and ask the developer to run `gh auth refresh -s project`. The runner's login is `gh api user --jq .login`.

Read all issues (`gh issue list --state all --limit 1000 --json number,title,state,stateReason,assignees,labels,body,closedByPullRequestsReferences`) and all cards (`gh project item-list 1 --owner Tawkeel-Graduation-project --limit 1000 --format json`). Match them by issue number.

**The Done gate.** Before closing an issue or moving a card to Done, check its "Done when" list on main the same way as step 4. **Met** or **Can't tell** passes. **Partly met** or **Not met** doesn't: list it, linked to its row in the issue table.

**"Merged" means** a pull request for that issue was merged into `main`, or commits naming the issue are on `origin/main`. A merged pull request that says `Part of #<issue>` **does not count**: the ticket still has work left. If every "Done when" item of such a ticket is already on main, list it as "ready to close?" and don't close it.

| What you find | The runner's own ticket | A teammate's ticket |
|---|---|---|
| Issue closed as completed, card not in Done | Move the card to Done | Move the card to Done if the work is merged; otherwise list it |
| Card in Done, issue still open | Close the issue as completed if the work is merged; otherwise list it | The same |
| Work merged, but issue open and card not in Done | Close the issue as completed and move the card to Done | List it |
| Open pull request into `main` that closes the issue, card in To Do or In Progress | Move the card to In Review | List it |

The Done gate applies to every move to Done and every close. Unassigned tickets: list them, change nothing.

Set a card's Status with `gh project item-edit --project-id PVT_kwDOE_MN2s4Bnf1L --id <item id> --field-id PVTSSF_lADOE_MN2s4Bnf1LzhmEK9U --single-select-option-id <id>` (To Do `64e38e2e`, In Progress `0497951a`, In Review `e793e9e8`, Done `2670c2d9`). Close with `gh issue close <issue> --reason completed`.

**Only list these, never change them:**
- pull requests merged into a branch other than `main` whose commits are not on `origin/main` (the work is lost until it gets a new PR);
- open parents whose sub-issues are all closed;
- open issues that are not on the board;
- tickets in the current sprint that are not ready: no single owner, no "Done when", or an open blocker (see "How a ticket is written" in `.claude/skills/work-ticket/SKILL.md`).

Log every change: issue, field, old value, new value, and the reason (the PR or commit). Log everything you listed and why. If a change fails, log it and carry on.

## 8. Write the report

Save to `docs/reviews/main-review-<YYYY-MM-DD>-<SHA>.md` in the developer's working copy (not committed). Structure:

```markdown
# Main review — <date> — origin/main @ <SHA>

Checks run: <list, with pass/fail> · Not run: <list and why>
Finished tickets checked: <n> (Met <a>, Partly <b>, Not met <c>, Can't tell <d>)
Issues: <total> (Critical <x>, High <y>, Medium <z>, Low <w>)

## Issues

Compared with: <last report SHA and date, or "first run"> · New <a> · Still open <b> · Fixed <c>

| # | Status | Severity | Type | Location | Description | Fault | Related ticket | Introduced by | Suggested owner | Confidence | Existing ticket |
|---|---|---|---|---|---|---|---|---|---|---|---|

## Fixed since last report
| Old # | Description | Fixed in (commit) |

## Smoke test
<what started, what each check returned>

## Finished tickets that couldn't be checked
| Ticket | Summary | Why |

## Board check
Changed automatically:
| Issue | Field | Was | Now | Reason |

Needs your approval (nothing changed):
| Issue | Problem | Suggested action |

## Issues by owner
<one line per person: count and the row numbers>
```

Column meanings:
- **Severity:** Critical (security hole, data leak, data loss, app down), High (feature broken or a Done ticket not met), Medium (partly met, missing required tests, wrong edge cases), Low (standards, cleanup).
- **Status:** New · Still open · Moved (compared with the last report).
- **Type:** Lint · Format · Types · Test failure · Missing test · Security · Dependency · Smoke test · Bug · Rule break · Done-ticket gap.
- **Location:** `path:line` on the reviewed SHA.
- **Description:** what happens, in one or two plain sentences.
- **Fault:** why it is wrong — the rule, doc or acceptance criterion it breaks, quoted short.
- **Related ticket:** the finished issue it belongs to (`#<issue>`), if any.
- **Confidence:** High / Medium / Low.

Sort by severity, then by owner.

Don't commit the report or paste it in an issue: it can list security problems that aren't fixed yet.

## 9. Finish

In chat, give: the SHA reviewed, the counts (new, still open, fixed), the top 5 issues by severity, how many board changes were made, and the report path. Then ask two things: which issue rows to turn into bug tickets, and which items in "Needs your approval" to act on. Create nothing until the team lead answers.

For each approved row, create a GitHub issue in the **Bug** format from "How a ticket is written" in `.claude/skills/work-ticket/SKILL.md` (actual, expected, steps, cause, done when), with one owner and the area label, on the Tawkeel Board. Group rows with the same root cause into one ticket.
