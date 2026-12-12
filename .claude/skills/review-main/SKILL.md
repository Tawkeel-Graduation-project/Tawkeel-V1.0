---
name: review-main
description: Audit of Tawkeel's main branch: lint/type/test, dependency scan, smoke test, project code rules and Done Jira tickets, reported as a triage table with owners; also syncs Jira and GitHub, moving the late side's status forward. Use when a developer types /review-main.
disable-model-invocation: true
---

# Review main

`/review-main` reviews the code on `origin/main` of `Tawkeel-Graduation-project/Tawkeel-V1.0` and writes **one report**: a table of every issue found, what is wrong, why it is wrong, and who it belongs to. The team lead reviews the table and decides which rows become bug tickets.

Options:
- `/review-main` — everything, but only the code that changed since the last report (see step 1). The first run, with no earlier report, is a full run.
- `/review-main full` — review all of main, even if there is an earlier report.
- `/review-main sprint <n>` — only Done tickets from `SCRUM Sprint <n>` (code checks still run on all of main).
- `/review-main area <frontend|backend|agent|security|ocr>` — limit the review to one area.

Write in simple, plain English.

## Hard rules

This skill reports; people decide. It makes **one kind of change without asking**: it syncs Jira and GitHub (step 7). For status, the side that is behind is moved forward: on the runner's own tickets, always; on teammates' tickets, only when one side is Done and the work is merged to main. For every other field, GitHub is updated to match Jira. Everything else needs the team lead's approval first, and it must never:
- create Jira tickets or GitHub issues (bug tickets, or missing GitHub issues for Jira tickets) without approval;
- change anything in **Jira** except two things in the sync: moving a ticket's status forward, and adding the `wont-do` label (step 7). It never moves a status backward, and it never edits other Jira fields or comments;
- close or delete anything;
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
- check only tickets that moved to Done since that report's date in step 4, plus Done tickets whose files changed;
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

Use the Atlassian (Jira) MCP tools: site `nouramshousha.atlassian.net`, project `SCRUM`. If they are not connected, stop and ask the developer to connect them.

1. Get the Done tickets: `project = SCRUM AND statusCategory = Done ORDER BY key` (add the sprint or area label if an option was given). Include Stories, Tasks, Bugs and Subtasks; skip Epics.
2. For each ticket read the summary, description, **acceptance criteria**, and the parent story's PRD id if any (PRD: `documents/Tawkeel PRD v0.4.md`).
3. Find its code: `git log origin/main --oneline --grep "SCRUM-<n>\b"`, then the files those commits touched, as they are now on main.
4. Check each acceptance criterion against the code on main:
   - **Met** — the code does it (and has a test where the rules require one).
   - **Partly met** — some of it is missing.
   - **Not met** — the code doesn't do it, or a later change broke it.
   - **Can't tell** — no commits mention the ticket, or it can't be checked from code (e.g. "agreed with a lawyer"). List these separately; they are not bugs.
   Only Partly met and Not met become rows in the issue table.

Batch the tickets about 10 per subagent and run them in parallel. Give each subagent the ticket text, the commit list and the worktree path.

## 5. Work out who each issue belongs to

Fill two columns:

**Introduced by** — from `git blame` on the faulty lines (or, for a Done-ticket gap, the Jira assignee of that ticket). Map git names to people:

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
- Search Jira for open bugs: `project = SCRUM AND type = Bug AND statusCategory != Done`. If a finding is already ticketed, put the key in **Existing ticket** so nobody files it twice.

## 7. Sync Jira and GitHub (the one change made without asking)

The team is moving from Jira to GitHub. Each Jira ticket `SCRUM-<n>` has one GitHub issue titled `SCRUM-<n>: <summary>` in `Tawkeel-Graduation-project/Tawkeel-V1.0`, on org Project #1 "Tawkeel Board".

The rules:
- **Status: the late side catches up, never backward.** Order: Idea / To Do → In Progress → In Review → Done. Who owns the ticket decides how far the skill may go:
  - **The runner's own tickets** (assigned to the developer running the skill; get them with the Atlassian user info tool): move whichever side is behind forward, in Jira or in GitHub, at any status.
  - **Teammates' tickets:** only one case. One side is **Done**, the other side isn't, and the work is **merged**: a merged pull request for `SCRUM-<n>` into main, or commits mentioning `SCRUM-<n>` on `origin/main`. Then move the late side to Done. Any other difference on a teammate's ticket (for example In Progress vs In Review, or Done with nothing merged) is listed for approval and not changed.
  - **Unassigned tickets:** list them; don't move them.
- **The Done gate.** Before moving any ticket to Done, on either side, check its acceptance criteria on main the same way as step 4:
  - **Met** or **Can't tell**: move it to Done.
  - **Partly met** or **Not met**, on the runner's own ticket: move it only as far as **In Review** (if that is still a step forward), and link the sync row to the issue row.
  - **Partly met** or **Not met**, on a teammate's ticket: don't move it. List it for approval, linked to the issue row.
  The side that is already Done is never moved back, so these tickets stay mismatched until someone decides. The report shows them.
- **All other fields: Jira wins**, so GitHub is updated to match Jira.

Run `gh auth status` first; if the `project` scope is missing, stop this step and ask the developer to run `gh auth refresh -s project`.

1. Pull all `SCRUM` tickets that are not Epics from Jira and all issues from GitHub (`gh issue list --state all --limit 1000 --json number,title,state,stateReason,assignees,labels,body`). Match them by the exact title prefix `SCRUM-<n>:` (so `SCRUM-61` does not match `SCRUM-614`).
2. For each pair, compare and fix where they differ:
   - **Status:** move the side that is behind forward, within the ownership rules and the Done gate above.
     - GitHub behind: set the Project's Status field (To Do `64e38e2e`, In Progress `0497951a`, In Review `e793e9e8`, Done `2670c2d9`; Jira "Idea" counts as To Do) with `gh project item-edit --project-id PVT_kwDOE_MN2s4Bnf1L --field-id PVTSSF_lADOE_MN2s4Bnf1LzhmEK9U`, and close the issue as completed if the new status is Done.
     - Jira behind: move the ticket with the Atlassian transition tool, one step at a time if the workflow needs it (for example In Progress → In Review → Done). If the workflow won't allow a move, leave the ticket alone and list it.
     - The GitHub issue is closed but its Project Status isn't Done (or the other way round): treat closed as Done.
     - Closed on GitHub as **not planned** (won't do, duplicate, dropped): don't move the Jira status. Add the label `wont-do` to the Jira ticket if it doesn't have it, and list the ticket in the report so the team lead can archive it in Jira or reopen the GitHub issue. This applies to teammates' tickets too, since only a label is added;
   - **Assignee**, mapped from the Jira person to their GitHub login (Noura → `nrshousha`, Mostafa → `MostafaElgamal78`, Esraa → `basicesraa`, Mahmoud → `mahmoud375`, Manal → `the-ever-shining-manal`). If a person can't be mapped, leave the assignee alone and list it;
   - **Title** (`SCRUM-<n>: <Jira summary>`), **labels** (area and release labels), **Sprint**, **Priority**, **Jira key** field, and **Parent issue**;
   - **Description and acceptance criteria:** replace the GitHub body with the Jira text, but first save the old GitHub body in the report so nothing is lost.
3. Do **not** do these without approval; list them in the report instead:
   - Jira tickets with **no GitHub issue** (creating one is adding a ticket);
   - GitHub issues titled `SCRUM-<n>:` whose Jira ticket doesn't exist or was deleted;
   - two GitHub issues for the same Jira key.
4. Log every status change with the reason: "own ticket", or "teammate, Done on <side>, merged in <PR or commit>". Log every status you didn't move with why (teammate rule, Done gate, workflow blocked, unassigned). Log every `wont-do` label added.
5. Log every change: where (Jira or GitHub), ticket or issue, field, old value, new value. If a change fails, log it and carry on.

## 8. Write the report

Save to `docs/reviews/main-review-<YYYY-MM-DD>-<SHA>.md` in the developer's working copy (not committed). Structure:

```markdown
# Main review — <date> — origin/main @ <SHA>

Checks run: <list, with pass/fail> · Not run: <list and why>
Done tickets checked: <n> (Met <a>, Partly <b>, Not met <c>, Can't tell <d>)
Issues: <total> (Critical <x>, High <y>, Medium <z>, Low <w>)

## Issues

Compared with: <last report SHA and date, or "first run"> · New <a> · Still open <b> · Fixed <c>

| # | Status | Severity | Type | Location | Description | Fault | Related ticket | Introduced by | Suggested owner | Confidence | Existing ticket |
|---|---|---|---|---|---|---|---|---|---|---|---|

## Fixed since last report
| Old # | Description | Fixed in (commit) |

## Smoke test
<what started, what each check returned>

## Done tickets that couldn't be checked
| Ticket | Summary | Why |

## Jira ↔ GitHub sync
Changed automatically:
| Where | Jira key | Issue | Field | Was | Now | Note |

Needs your approval (nothing changed):
| Jira key | Problem | Suggested action |

Old GitHub descriptions that were replaced: <in a collapsed `<details>` block per issue>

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
- **Related ticket:** the Done ticket it belongs to, if any.
- **Confidence:** High / Medium / Low.

Sort by severity, then by owner.

Also write the same rows to `docs/reviews/main-review-<YYYY-MM-DD>-<SHA>.csv` (columns: Summary, Description, Severity, Labels, Assignee, Related ticket) so approved rows can be imported to Jira later.

## 9. Finish

In chat, give: the SHA reviewed, the counts (new, still open, fixed), the top 5 issues by severity, how many Jira tickets and GitHub issues were synced, and the report path. Then ask two things: which issue rows to turn into bug tickets, and which items in "Needs your approval" to act on (for example, creating the missing GitHub issues). Create nothing until the team lead answers.
