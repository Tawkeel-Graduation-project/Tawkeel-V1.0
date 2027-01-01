---
name: work-ticket
description: 'Take one Tawkeel GitHub issue (or up to 3 small related ones combined) from start to pull request — read the issue, its parent and the PRD, branch, plan, build with tests, check, open the PR and update the Tawkeel Board. Use when a developer types /work-ticket #<issue> or /work-ticket SCRUM-<n>, or says "start #n" or "ship #n".'
disable-model-invocation: true
---

# Work a ticket

`/work-ticket #<issue>` takes a GitHub issue from start to an open pull request in this repo (`Tawkeel-Graduation-project/Tawkeel-V1.0`).

- **A plain number is a GitHub issue number:** `/work-ticket 374` means #374, not SCRUM-374.
- **Old keys still work:** `/work-ticket SCRUM-448` finds the issue whose title starts with `SCRUM-448:`.
- `/work-ticket #<a> #<b> …` does up to 3 tickets in **one** pull request, only if they pass the combine rules (step 2b).
- `/work-ticket #<issue> ship` runs only the shipping part (step 6 on).
- `/work-ticket #<issue> merged` runs only the after-merge part (step 9).

Before starting, say the issue number and title in one line, so a wrong number is caught early.

**Why combine:** every pull request runs CI (lint, tests with a database, Docker build). Fewer, small-but-related PRs save CI minutes and review time. Big or risky work stays alone so reviews stay careful.

Write in simple, plain English. Folder rules win over this skill: `frontend/AGENTS.md` for anything in `frontend/`.

Always use the **PRD** and the **project context** for the ticket:
- PRD: `documents/Tawkeel PRD v0.4.md` (local, not in git). If it is missing, ask the developer for it. The PRD story id (C5, L4, S9 …) is usually in the issue title or the parent story.
- Context and decisions: `context.md`, and the design docs in `docs/` (`ai.md`, `auth.md`, `security-design.md`, `security-trust-boundaries.md`, `integration-plan.md`, `configuration.md`).
- If the ticket, the PRD and the docs disagree, ask (see "Waiting for someone"). Never pick one quietly.

Always run the checks locally before pushing. Never push to "see what CI says".

Always write tests for business rules, request states, approval gates, permissions (client / lawyer / admin), ownership ("users see only their own data"), limits and rate limits, redaction of personal data, and AI output validation. Other code gets tests where the existing tests do the same kind of thing.

Always run code review and a security review on the diff before opening the PR.

## Tracking: GitHub only

GitHub is the only place tickets live. The team stopped using Jira, so never read from it or write to it. Issues moved from Jira keep their old key in the title (`SCRUM-<n>: …`) for history. New issues start with a module code instead (see "How a ticket is written").

- Repo `Tawkeel-Graduation-project/Tawkeel-V1.0`, org Project **#1 "Tawkeel Board"**. Use `gh`. Run `gh auth status` first; if the `project` scope is missing: `gh auth refresh -s project`.
- Issue types: Epic, Story, Task, Bug, Subtask.
- Project fields: **Status** (To Do → In Progress → In Review → Done), **Sprint** (iteration), **Module** (the epic), **Priority**. The old **Jira key** field is history: leave it alone.
- Labels show the area and the release: `frontend`, `backend`, `agent`, `security`, `eval`, `bug`, `ocr`, and `jan-must` / `jan-should` / `jan-mvp` / `final-june` / `sem2`.
- Closing an issue moves its card to Done by itself (board workflow "Item closed"). Check that it did.

Find the issue for an old key (check the exact prefix, so `SCRUM-61` does not match `SCRUM-614`):

```bash
gh issue list --state all --search "SCRUM-<n> in:title" --json number,title \
  --jq '.[] | select(.title | startswith("SCRUM-<n>:"))'
```

Parent, sub-issues and blockers:

```bash
R=repos/Tawkeel-Graduation-project/Tawkeel-V1.0/issues/<issue>
gh api $R/parent --jq '"#\(.number) \(.title)"'          # 404 = no parent
gh api $R/sub_issues --jq '.[] | "#\(.number) \(.state) \(.title)"'
gh api $R/dependencies/blocked_by --jq '.[] | "#\(.number) \(.state) \(.title)"'
```

Move an issue on the board (Status option ids: To Do `64e38e2e`, In Progress `0497951a`, In Review `e793e9e8`, Done `2670c2d9`):

```bash
ITEM=$(gh api graphql -F n=<issue> -f query='query($n:Int!){repository(owner:"Tawkeel-Graduation-project",name:"Tawkeel-V1.0"){issue(number:$n){projectItems(first:5){nodes{id project{number}}}}}}' \
  --jq '.data.repository.issue.projectItems.nodes[] | select(.project.number==1) | .id')
gh project item-edit --project-id PVT_kwDOE_MN2s4Bnf1L --id "$ITEM" \
  --field-id PVTSSF_lADOE_MN2s4Bnf1LzhmEK9U --single-select-option-id <option-id>
```

In this skill:
- "Move the ticket to X" means: set its Status on the board to X.
- "Comment on the ticket" means: `gh issue comment <issue> --body …`, @mentioning the person by GitHub login (table below).
- **Only change tickets assigned to the developer running this skill** (`gh api user --jq .login`). Never move, reassign or edit someone else's ticket. Comments on other tickets are fine when you need to ask something.

## How a ticket is written

Use this for every new ticket, and to judge whether a ticket is ready. Don't copy the style of the older imported tickets.

A ticket describes **a result someone can check**, not a piece of code to build. It has one owner, takes 1–3 days and fits in one PR.

- **Title:** a module code and number, then the result in plain words: "BOK2: Either side can cancel a meeting and get new times", not "Cancel endpoints". No "As a user…". If it needs "and", it is probably two tickets.
- **Number:** the order inside the module. For a new ticket, take the module's highest number (open and closed) plus one.
- **Side:** when two people build one feature, both tickets get the same number and the same title, plus the side: `BOK1-BE: Client books a meeting after the lawyer accepts` and `BOK1-FE: Client books a meeting after the lawyer accepts`. The FE ticket is a sub-issue of the BE one. Another kind of part names itself, such as `RAG2-TEST`. A ticket that changes only one side gets that side too. No side means one person changes both.
- **Sub-issue:** only when a second person must do part of it. Smaller steps are a checklist inside the ticket.
- **Never split by layer and stop there.** If the backend needs a screen to be useful, the ticket covers both, or it is a BE and FE pair with the same number. Each one has its own "Done when", its own PR, and closes by itself. The feature is finished when both are closed.
- **Agree on the API first.** Before a pair starts, write the endpoints, what each one receives and what it returns in the BE ticket. The FE ticket can then be built with fake data in its tests and practice mode, and connected when the backend is merged. Until the API is written down, the FE ticket is blocked.

| Code | Module | Code | Module |
|---|---|---|---|
| RAG | Legal assistant and chat | TST | Automatic tests |
| GUE | Guests and free questions | UI | Changes across many screens |
| INT | Intake agent and case summary | EVA | Measuring AI quality |
| REQ | Finding a lawyer and requests | DEM | Demo |
| BOK | Booking | LAW | Needs a lawyer |
| WRK | Lawyer workspace | AUT | Accounts and login |
| PRE | Case preparation | VER | Lawyer verification |
| CON | Contracts and drafting | RED | Redaction and server model |
| OPS | Hosting and monitoring | SEC | Security |
| DOC | Documents and scans | | |

**One open ticket per module, per side.** Open means In Progress or In Review. This keeps two people from changing the same files:

- BE and FE tickets in one module can be open together. BOK2-BE can start when BOK1-BE is merged, even if BOK1-FE is still open.
- A ticket with no side waits for both sides, and blocks both.
- Tickets combined in one PR (step 2b) count as one.
- Research, LAW and TEST tickets don't change the app, so they never block.

| Kind (issue type) | Body |
|---|---|
| Feature (Story or Task) | **Why** (one line) · **Done when** (2–4 checks) · **Not included** and **Blocked by** (only if needed) |
| Bug (Bug) | **Actual** · **Expected** · **Steps to reproduce** · **Cause** (if known, with file) · **Done when** |
| Research (Task) | **Question** · **Time limit** · **Decision it leads to** · **Done when** (the answer is written down, and where) |

**Ready** means: one owner, a "Done when", no open blocker, and it is in the current sprint. **Done** means: merged to main, and someone other than the author checked the "Done when" list.

Show the developer the draft and create it only after they say yes:

```bash
gh issue create --title "<CODE><number>[-BE|-FE]: <result>" --body-file <file> --label <area>,<release> --assignee <login> --project "Tawkeel Board"
```

Then set its issue type, parent, Status and Sprint. If you can't set one of them, tell the developer which.

## Who owns what

| Area | Owner (name / GitHub login) |
|---|---|
| Frontend, agents (intake, RAG answers, matching), product and business points | Noura Shousha / `nrshousha` |
| Security, AI safety, redaction review | Mostafa Elgamal / `MostafaElgamal78` |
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

Then catch up on finished work: `gh pr list --author @me --state merged --limit 5 --json number,title,mergedAt,closingIssuesReferences`. If one of them was merged in the last 7 days and step 9 wasn't done for it, do step 9 now.

## 2. Read the ticket and what it points to

Read:
- the issue with its comments: `gh issue view <issue> --json number,title,body,assignees,labels,state,stateReason,projectItems,comments`;
- its **parent** story and the epic. Acceptance criteria often live on the story;
- the issues it is **blocked by**, and whether they are closed;
- the PRD section for the story id.

In the older tickets, acceptance criteria may be called "Acceptance criteria" or "Done when". Both count.

**Stop and tell the developer** if:
- the ticket is not assigned to them;
- the issue is already closed;
- it is not in the current sprint (ask whether to pull it in first);
- it has a blocker that is still open;
- another ticket with the same module code and the same side (or no side) is In Progress or In Review (see the rules in "How a ticket is written"). Name it, its owner and its PR;
- there is no "Done when" on the ticket, its story or in the PRD. Offer to draft one in the format above.

**Waiting for someone.** When you stop for someone (a decision, a missing detail, a layer question):
1. Comment on the ticket with the question and @mention that person.
2. Add the label `needs-decision` (business or product point for Noura) or `needs-info` (a missing detail): `gh issue edit <issue> --add-label needs-decision`. If the label does not exist yet: `gh label create needs-decision` / `gh label create needs-info`.
3. Tell the developer the ticket now waits. Do not start building.

When the answer comes, remove the label and go on.

## 2b. Combine small tickets (save CI minutes)

Do this for every `/work-ticket` run, even with one ticket.

1. List the developer's other To Do tickets on the board, and keep the current sprint only:
   `gh project item-list 1 --owner Tawkeel-Graduation-project --limit 1000 --format json --jq '.items[] | select(.status == "To Do" and (.assignees // [] | index("<login>"))) | {n: .content.number, t: .title, sprint: .sprint.title}'`
2. Read each candidate (step 2) and keep it **only if all of these are true**, for it **and** for the main ticket:
   - same parent story (or, for bugs and tasks, the same epic and the same area label);
   - assigned to the same developer;
   - small: one small endpoint, one small screen part, a fix, a test or a follow-up. All tickets together about 300 changed lines or less;
   - not blocked, not waiting for anyone, not labelled `security` unless all of them are.
3. At most **3 tickets** in one pull request, the main one included.
4. If one or more pass, ask in one line, e.g. "#201 and #202 can go in the same PR as #200 (same story #180, small). Combine?" Combine only if they say yes. If none pass, say nothing and go on alone.
5. If the developer typed several issues, check them with the same rules. Any ticket that fails gets its own PR: say which and why in one line.

**When combined:** do steps 3–8 for all tickets together:
- move **every** ticket to In Progress;
- one branch: `<type>/<a>-<b>-<short-slug>`;
- **one commit per ticket**, so a ticket can be reverted alone;
- build and test them one by one; if one turns out bigger or riskier than it looked, take it out and give it its own PR;
- the PR body lists every issue and has one short section per ticket.

## 3. Claim it

- Move the ticket to **In Progress** on the board (only if it is assigned to the developer).
- Create the branch, using the repo's naming:

```bash
git switch -c <type>/<issue>-<short-slug>      # type: feat, fix, test, docs, chore
```

## 4. Plan

Write a short plan before code:
- what changes, by folder (`backend/app/…`, `services/…`, `frontend/src/…`, `backend/alembic` migrations, `docs/`);
- which tests prove it, mapped to the acceptance criteria — written first for business rules, states, approvals, permissions, ownership and redaction;
- what you reuse (existing services in `services/`, shared UI in `frontend/src/components` and the `/ui` catalog);
- the security points the change touches (from `docs/security-design.md`: auth and roles, untrusted input, approval gates, data isolation and tool allowlisting, document uploads, audit trail).

Show the plan, then continue unless the developer asked to approve plans first. For tickets labelled `security`, or anything touching auth, approvals, redaction or a migration, always wait for the developer's OK on the plan.

## 5. Build

- Call the Skill tool with `tdd` (if it is installed) for business rules, states, permissions, ownership, limits and redaction. Put the issue number or the acceptance-criterion in each test name or docstring.
- Frontend: read the right guide in `node_modules/next/dist/docs/` before writing Next.js code (see `frontend/AGENTS.md`). For UI work, follow the repo's design skills (`unslop-ui`, `web-design-guidelines`).
- Stay inside the ticket(s). Write extra work down for the final report instead of doing it, as a draft ticket in the format above.
- **Gap, bug, edge case or design change:** don't decide it in code.
  - A business or product point: comment on the ticket, @mention Noura, label `needs-decision`.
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
npm test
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

PR title: `<type>: <what changed> (#<issue>)`. Commits use the same ending, so `/review-main` can find the code for a ticket. If the issue has an old key, write both: `(SCRUM-<n>, #<issue>)`.

The repo has a template (`.github/pull_request_template.md`), and a CI check fails if the ticket line or the Deployment section is missing. Use its headings. PR body, in this order:

1. **Ticket line**, one per ticket (see "Closes or Part of" below).
2. **What changed**, in a few plain lines, with the PRD story id and the "Done when" items covered.
3. **How it was tested**: commands, and screenshots in Arabic for screens.
4. **Security points touched**, or "none".
5. **Docs changed** in `docs/`, if any.
6. **Deployment** (see below).
7. **Left out**, with a follow-up note, if anything.

### Closes or Part of

Go through the ticket's "Done when" list and compare it with the diff:

- **Every item is done in this PR** (or already on `main`): write `Closes #<issue>`. Merging closes the ticket.
- **Some items are left:** write `Part of #<issue>`, then list what is left. The ticket stays open after the merge.
- **Parent story or epic:** always `Part of #<parent>`, never `Closes`.
- **No ticket at all** (small chores only): write `No ticket: <reason>`.

A PR with several tickets has one line each, and they can differ.

Watch out:
- GitHub closes an issue when `close`, `fix` or `resolve` (any form) comes right before its number, in the PR body **or in a commit message**. For a `Part of` ticket, never write those words before the number anywhere.
- Closing only works when the PR's base is `main`. A PR merged into another branch closes nothing and its code never reaches main.

After opening the PR, check that GitHub read it the way you meant. This must list exactly the `Closes` tickets:

```bash
gh pr view --json closingIssuesReferences --jq '.closingIssuesReferences[].number'
```

### Deployment

Every PR has this section, so the person deploying never has to guess. Work it out from the diff, not from memory. If nothing is needed, write "Nothing to do beyond the normal deploy." under the `## Deployment` heading. Otherwise list only what applies:

| If the diff has | Write |
|---|---|
| a new or changed env var | its name, which service needs it (backend or frontend), if it is required, and an example or how to generate it. **Never a real value.** Say if it must be set **before** the deploy. A `NEXT_PUBLIC_…` variable needs a new frontend build |
| a migration in `backend/alembic` | its id, what it changes, if it can be undone, and if it can lock or rewrite a big table. The backend container runs `alembic upgrade head` when it starts, unless `MIGRATE_ON_START=false` |
| a script to run once (corpus load, re-seal, backfill) | the exact command, where to run it from, before or after the deploy, and if it is safe to run twice |
| a new scheduled job | the command and how often it runs |
| changes on both backend and frontend | which one must be deployed first |
| a new outside service, domain or CORS origin | what to set up, and who has the account |

End the section with:
- **Check after deploy:** one or two things to look at, for example `/health/ready` and the screen that changed;
- **Rollback:** how to go back, and whether the migration makes that unsafe (see `docs/setup.md`).

### Watch CI, then ask for the review

```bash
gh pr checks --watch --fail-fast
```

Right after the PR opens it can say that no checks are reported yet. Wait a little and run it again.

If a check fails:
1. Read the log: `gh run view <run id> --log-failed`.
2. Reproduce it locally, fix the cause, run all the checks from step 6 again, then push once. Never skip or weaken a test to get green.
3. If the failure isn't from this PR (for example a new security warning in a package it doesn't touch), or it still fails after two fixes, stop and tell the developer what you found.

Only when everything is green, ask for the review from step "Reviews" (`gh pr edit --add-reviewer <login>`).

Then update the board:
- a `Closes` ticket: move it to **In Review**. No comment is needed, GitHub links the PR to the issue;
- a `Part of` ticket: keep it **In Progress**.

## 8. Report

Five lines at most:
- what changed;
- how it was checked;
- the PR link, whether it closes the ticket or is only part of it, and the deployment steps if there are any;
- anything left or found, with comment links and draft tickets;
- the developer's next ready ticket (same query as step 2b).

## 9. After merge

- Check that the PR was merged into `main`.
- **`Closes` ticket:** check that the issue closed and that its card is in **Done**. Fix the card if it isn't (only the developer's own ticket).
- **`Part of` ticket:** check that it is still open and **In Progress**, and comment what is left. If the PR closed it by accident, tell the developer.
- Remind the developer of the PR's deployment steps, and who has to do them.
- If every sub-issue of the parent is now closed, tell the developer so they can close the parent. Don't close it yourself unless it is theirs.
- **Tell whoever was waiting.** For each ticket this PR closed, list the open tickets it was blocking:
  `gh api repos/Tawkeel-Graduation-project/Tawkeel-V1.0/issues/<issue>/dependencies/blocking --jq '.[] | select(.state=="open") | "#\(.number) \(.title) \([.assignees[].login] | join(","))"'`
  Also look for open tickets whose text or comments say they wait for this ticket or PR. Then, on each one, comment once and @mention its owner: "#<issue> is merged to main (PR #<pr>), so this no longer waits for it." Check its other blockers first, and name any that are still open. Skip it if the comment is already there. A `Part of` PR unblocks nothing unless the part they need is in it.
- If this was a backend change that a frontend ticket waits on, comment on that frontend ticket, one line per endpoint, e.g. "POST /client/requests is merged to main. Contract test updated."
