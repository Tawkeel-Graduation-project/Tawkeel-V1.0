---
name: work-ticket
description: Take one Tawkeel ticket (or up to 3 small related tickets combined) from start to pull request — read the ticket in Jira and its GitHub issue, its parent story and the PRD, branch, plan, build with tests, check, open the PR and update both Jira and the GitHub Project. Use when a developer types /work-ticket SCRUM-<n> or /work-ticket #<issue>, or says "start SCRUM-n" or "ship SCRUM-n".
disable-model-invocation: true
---

# Work a ticket

`/work-ticket SCRUM-<n>` takes Jira ticket `SCRUM-<n>` from start to an open pull request in this repo (`Tawkeel-Graduation-project/Tawkeel-V1.0`). A plain number (`/work-ticket 352`) means `SCRUM-352`. `/work-ticket #460` means GitHub issue #460: read its title (`SCRUM-<n>: …`) to get the Jira key. `/work-ticket SCRUM-<n> SCRUM-<m> …` does up to 3 tickets in **one** pull request, only if they pass the combine rules (step 2b). `/work-ticket SCRUM-<n> ship` runs only the shipping part (step 6 on).

**Why combine:** every pull request runs CI (lint, tests with a database, Docker build). Fewer, small-but-related PRs save CI minutes and review time. Big or risky work stays alone so reviews stay careful.

Write in simple, plain English. Folder rules win over this skill: `frontend/AGENTS.md` for anything in `frontend/`.

Always use the **PRD** and the **project context** for the ticket:
- PRD: `documents/Tawkeel PRD v0.4.md` (local, not in git). If it is missing, ask the developer for it. The PRD story id (C5, L4, S9 …) is usually in the Jira summary or the parent story.
- Context and decisions: `context.md`, and the design docs in `docs/` (`ai.md`, `auth.md`, `security-design.md`, `security-trust-boundaries.md`, `integration-plan.md`, `configuration.md`).
- If the ticket, the PRD and the docs disagree, ask (see "Waiting for someone"). Never pick one quietly.

Always run the checks locally before pushing. Never push to "see what CI says".

Always write tests for business rules, request states, approval gates, permissions (client / lawyer / admin), ownership ("users see only their own data"), limits and rate limits, redaction of personal data, and AI output validation. Other code gets tests where the existing tests do the same kind of thing.

Always run code review and a security review on the diff before opening the PR.

## Tracking: Jira and GitHub (during the move)

The team is moving from Jira to GitHub. Until the developer says the move is finished, **every ticket lives in both places, and the skill updates both**: status, comments, labels. Never update only one.

Each Jira ticket `SCRUM-<n>` has one GitHub issue titled `SCRUM-<n>: <summary>` (with the same key in the Project's **Jira key** field). Issues made after the move may have no Jira ticket: then work on GitHub only, and say so in the report.

**If Jira and GitHub disagree**, follow the same sync rules as `/review-main` (step 7 of `.claude/skills/review-main/SKILL.md`), and tell the developer what you changed:
- **Status:** the side that is behind moves forward to match the other, never backward. On the developer's own tickets, at any status. On teammates' tickets, only when one side is Done and the work is merged to main; otherwise tell the developer and change nothing. Before moving anything to Done, check its acceptance criteria on main: if they are not met, move it only as far as In Review (own ticket) or leave it (teammate's ticket).
- **Closed on GitHub as not planned:** don't move the Jira status; add the `wont-do` label to the Jira ticket.
- **Every other field** (assignee, title, labels, sprint, description, acceptance criteria): Jira wins, so update GitHub to match Jira.

### Jira

- Site: `nouramshousha.atlassian.net`, project key `SCRUM`, board 1 (sprints named `SCRUM Sprint <n>`).
- Use the Atlassian (Jira) MCP tools. If they are not connected, stop and ask the developer to add them: `claude mcp add --transport http atlassian https://mcp.atlassian.com/v1/mcp`, then `/mcp` to sign in.
- Statuses: **Idea** (not ready) → **To Do** (ready) → **In Progress** → **In Review** → **Done**.
- Work types: Epic → Story / Task / Bug → Subtask. Subtasks of one story are the usual unit of work.
- Labels show the area and the release: `frontend`, `backend`, `agent`, `security`, `eval`, `bug`, `ocr`, and `jan-must` / `jan-should` / `jan-mvp` / `final-june`.

### GitHub

- Repo `Tawkeel-Graduation-project/Tawkeel-V1.0`, org Project **#1 "Tawkeel Board"**. Use `gh` (run `gh auth status` first; if the `project` scope is missing: `gh auth refresh -s project`).
- Issue types match Jira: Epic, Story, Task, Bug, Subtask. The parent story is the issue's **Parent issue**.
- Project fields: **Status** (To Do → In Progress → In Review → Done), **Sprint** (iteration), **Module** (the epic), **Priority**, **Jira key**. Area and release are labels, as in Jira.
- Find the issue for a Jira key (check the exact prefix, so `SCRUM-61` does not match `SCRUM-614`):

```bash
gh issue list --state all --search "SCRUM-<n> in:title" --json number,title \
  --jq '.[] | select(.title | startswith("SCRUM-<n>:"))'
```

- Move an issue on the board (Status option ids: To Do `64e38e2e`, In Progress `0497951a`, In Review `e793e9e8`, Done `2670c2d9`):

```bash
ITEM=$(gh api graphql -F n=<issue> -f query='query($n:Int!){repository(owner:"Tawkeel-Graduation-project",name:"Tawkeel-V1.0"){issue(number:$n){projectItems(first:5){nodes{id project{number}}}}}}' \
  --jq '.data.repository.issue.projectItems.nodes[] | select(.project.number==1) | .id')
gh project item-edit --project-id PVT_kwDOE_MN2s4Bnf1L --id "$ITEM" \
  --field-id PVTSSF_lADOE_MN2s4Bnf1LzhmEK9U --single-select-option-id <option-id>
```

### Both

- **Only change tickets assigned to the developer running this skill** (Jira assignee and GitHub assignee). Never move, reassign or edit someone else's ticket. Comments on other tickets are fine when you need to ask something.
- "Move the ticket to X" in this skill means: move the Jira ticket **and** set the GitHub issue's Project Status to X.
- "Comment on the ticket" means: the same comment on the Jira ticket **and** on the GitHub issue (`gh issue comment <issue> --body …`), @mentioning the person in each (Jira name / GitHub login, from the table below).

## Who owns what

| Area | Owner (Jira name / GitHub login) |
|---|---|
| Frontend, agents (intake, RAG answers, matching), product and business points | Noura Shousha / `nrshousha` |
| Security, AI safety, redaction review | Mostafa Elgamal / `MostafaElgamal78` (use his newer Jira account) |
| Backend, database, deployment | Mahmoud Elgendy / `mahmoud375` and Manal Anwer / `the-ever-shining-Manal` |
| OCR and documents | Esraa Alaa El-Din / `basicesraa` and Manal Anwer / `the-ever-shining-Manal` |

**Business and product points go to Noura, never into code.** Technical questions about a layer go to that layer's owner. If something fits no row, ask the developer instead of guessing.

## Reviews

Every PR gets the AI review (step 6) and **one person** from the team. Pick the reviewer like this:
- the owner of the area the PR touches, from the table above;
- if the author is that owner, the other owner of that area, or Noura;
- add **Mostafa** too when the PR touches `backend/app/auth/`, `backend/app/approvals/`, `services/security/`, redaction, file uploads, secrets, CORS or rate limits.

Nobody approves their own PR.

## 1. Get up to date

```bash
git switch main && git pull
```

If the working tree is not clean, stop and tell the developer. Do not stash or reset their work.

## 2. Read the ticket and what it points to

With the Jira tools, read:
- the ticket: summary, description, acceptance criteria ("Done when"), labels, assignee, status, sprint, comments;
- its GitHub issue (`gh issue view <issue> --json title,body,assignees,labels,state,projectItems,comments`): comments posted only on GitHub count too;
- its **parent** story (and the epic) — acceptance criteria often live on the story;
- its links: "is blocked by" tickets and their status;
- the PRD section for the story id.

**Stop and tell the developer** if:
- the ticket is not assigned to them;
- it is still **Idea** (not ready) — ask whether to move it to To Do first;
- it has a blocker that is not **Done**;
- there are no acceptance criteria on the ticket, its story or in the PRD.

**Waiting for someone.** When you stop for someone (a decision, a missing detail, a layer question):
1. Comment on the ticket (Jira and GitHub) with the question and @mention that person.
2. Add the label `needs-decision` (business or product point for Noura) or `needs-info` (a missing detail), in Jira and on the GitHub issue (`gh issue edit <issue> --add-label needs-decision`). If the GitHub label does not exist yet: `gh label create needs-decision` / `gh label create needs-info`.
3. Tell the developer the ticket now waits. Do not start building.

When the answer comes (on either side), remove the label in both places and go on.

## 2b. Combine small tickets (save CI minutes)

Do this for every `/work-ticket` run, even with one ticket.

1. List the developer's other ready tickets in Jira:
   `project = SCRUM AND assignee = currentUser() AND status = "To Do" AND sprint in openSprints() ORDER BY rank`
   and on the board, to catch issues made only on GitHub:
   `gh project item-list 1 --owner Tawkeel-Graduation-project --limit 1000 --format json --jq '.items[] | select(.status == "To Do" and (.assignees // [] | index("<login>"))) | {n: .content.number, t: .title, sprint: .sprint.title}'` (keep the current sprint only)
2. Read each candidate (step 2) and keep it **only if all of these are true**, for it **and** for `SCRUM-<n>`:
   - same parent story (or, for bugs and tasks, the same epic and the same area label);
   - assigned to the same developer;
   - small: one small endpoint, one small screen part, a fix, a test or a follow-up. All tickets together about 300 changed lines or less;
   - not blocked, not waiting for anyone, not labelled `security` unless all of them are.
3. At most **3 tickets** in one pull request, `SCRUM-<n>` included.
4. If one or more pass, ask in one line, e.g. "SCRUM-353 and SCRUM-354 can go in the same PR as SCRUM-352 (same story SCRUM-255, small). Combine?" Combine only if they say yes. If none pass, say nothing and go on alone.
5. If the developer typed several keys, check them with the same rules. Any ticket that fails gets its own PR: say which and why in one line.

**When combined:** do steps 3–8 for all tickets together:
- move **every** ticket to In Progress;
- one branch: `<type>/scrum-<n>-<m>-<short-slug>`;
- **one commit per ticket**, so a ticket can be reverted alone;
- build and test them one by one; if one turns out bigger or riskier than it looked, take it out and give it its own PR;
- the PR body lists every key and has one short section per ticket.

## 3. Claim it

- Move the ticket to **In Progress** in Jira **and** on the GitHub board (only if it is assigned to the developer).
- Create the branch, using the repo's naming:

```bash
git switch -c <type>/scrum-<n>-<short-slug>      # type: feat, fix, test, docs, chore
```

## 4. Plan

Write a short plan before code:
- what changes, by folder (`backend/app/…`, `services/…`, `frontend/src/…`, `backend/alembic` migrations, `docs/`);
- which tests prove it, mapped to the acceptance criteria — written first for business rules, states, approvals, permissions, ownership and redaction;
- what you reuse (existing services in `services/`, shared UI in `frontend/src/components` and the `/ui` catalog);
- the security points the change touches (from `docs/security-design.md`: auth and roles, untrusted input, approval gates, data isolation and tool allowlisting, document uploads, audit trail).

Show the plan, then continue unless the developer asked to approve plans first. For tickets labelled `security`, or anything touching auth, approvals, redaction or a migration, always wait for the developer's OK on the plan.

## 5. Build

- Call the Skill tool with `tdd` (if it is installed) for business rules, states, permissions, ownership, limits and redaction. Put the ticket key or the acceptance-criterion in each test name or docstring.
- Frontend: read the right guide in `node_modules/next/dist/docs/` before writing Next.js code (see `frontend/AGENTS.md`). For UI work, follow the repo's design skills (`unslop-ui`, `web-design-guidelines`).
- Stay inside the ticket(s). Write extra work down for the final report instead of doing it.
- **Gap, bug, edge case or design change:** don't decide it in code.
  - A business or product point: comment on the ticket (Jira and GitHub), @mention Noura, label `needs-decision`.
  - A layer point: ask the layer owner the same way.
  - A docs change (API contract, AI behaviour, security design, configuration): update the right file in `docs/` in the same PR. A change to an API the frontend uses also updates the contract tests (`backend/tests/test_frontend_contract.py`).
- **Never:**
  - return another user's data — check ownership in the API, not only in the screen;
  - check permissions only in the screen;
  - send client text to an outside LLM without the redaction step;
  - treat user, document or retrieved text as instructions to the model (it is untrusted data);
  - let the AI invent facts silently — failures must show, and answers need their sources;
  - skip a human approval gate for an approval-required action;
  - put personal data in URLs, query strings or logs;
  - keep tokens or personal data in `localStorage` or `sessionStorage` unless the existing auth code already does it that way;
  - write UI text in English only — the app is Arabic first and right to left;
  - commit secrets, `.env` or `frontend/.env.local`, or real client data;
  - add a stub endpoint or a fake success response;
  - run seeds, `alembic downgrade` or tests against the shared or demo database (tests use `tawkeel_test` only), or edit a migration that is already on `main`.

## 6. Check

Run these. They must all pass:

```bash
# backend + services (from backend/)
cd backend
uv lock --check
uv run ruff check --config pyproject.toml . ../services
uv run ruff format --check --config pyproject.toml . ../services
uv run pytest -q
```

- Run the tests **with** `TEST_DATABASE_URL` set (see `docs/setup.md`, "Tests and lint") whenever the change touches the database, queries, migrations, ownership or the request flow. Without it the integration tests skip locally but fail in CI.
- A migration: run `uv run alembic upgrade head` on `tawkeel_test`.
- A new env var: add it to `backend/app/core/config.py`, `.env.example` and `docs/configuration.md` (and `docker-compose.yml` if the app container needs it).
- A change to `backend/Dockerfile` or dependencies: `docker build --file backend/Dockerfile --tag tawkeel-backend:local .`

```bash
# frontend (from frontend/), when it changed
cd frontend
npm run lint
npm run build
```

Frontend: open the screen in the browser (the `frontend` launch config, or `frontend-practice` for practice mode) in Arabic, right to left, at phone and desktop width. Check the empty, loading and error states too.

Fix failures. Never skip or weaken a test to get green.

**Never push before every check above passes locally.** After review comments, fix all of them, run the checks again, then push **once**.

Then call the Skill tool with `code-review` on the diff (if installed), run `/security-review`, and do the security check:
- a client cannot see another client's data; a lawyer sees only the approved summary, and the client's name and contact only after accepting;
- permissions and roles are checked in the API;
- input is validated and size-limited;
- client text going to an outside LLM is redacted;
- AI output is validated (Pydantic) and failures are visible;
- important actions are written to the audit log;
- no personal data in URLs or logs; no secrets;
- new dependencies are needed and maintained.

## 7. Open the pull request

```bash
git push -u origin HEAD
gh pr create --base main
```

PR title: `<type>: <what changed> (SCRUM-<n>)`, like the repo's commits.

PR body:
- `Closes #<issue>` for each GitHub issue (one line each), so merging closes it;
- the Jira key(s) with links (`https://nouramshousha.atlassian.net/browse/SCRUM-<n>`);
- the PRD story id and the acceptance criteria covered;
- the security points touched (or "none");
- docs changed in `docs/`, if any;
- new env vars, and that they must be added to the deployed environment;
- what you tested and how (commands, screenshots in Arabic for screens);
- anything left out, with a follow-up note.

Ask for the review from step "Reviews" (`gh pr edit --add-reviewer <login>`).

Then on each ticket, in Jira **and** GitHub: comment with the PR link, and move it to **In Review**. (The `Closes #<issue>` line also links the PR to the issue on GitHub.)

## 8. Report

Five lines at most:
- what changed;
- how it was checked;
- the PR link;
- anything left or found (with the Jira and GitHub comment links), and any place where Jira and GitHub disagreed and what was synced;
- the developer's next ready ticket (same queries as step 2b, Jira and GitHub).

## 9. After merge

- Move the ticket(s) to **Done** in Jira and on the GitHub board (only the developer's own). The GitHub issue closes itself from `Closes #<issue>`; check it did, and that its Status is Done.
- If every subtask of the parent story is now Done (Jira, or the parent issue's sub-issues progress on GitHub), tell the developer so they can close the story — don't close it yourself unless it is theirs.
- If this was a backend change that a frontend ticket waits on, comment on that frontend ticket (Jira and GitHub), one line per endpoint, e.g. "POST /client/requests is merged to main. Contract test updated."

## When the move is finished

When the developer says the team has stopped using Jira: delete the "Tracking" rules about Jira and the Jira/GitHub sync rules (here and in `/review-main` step 7), make GitHub issues (`#<issue>`) the main input, and drop the JQL queries and Jira steps. Keep the `SCRUM-<n>` titles for history.
