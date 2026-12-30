---
name: legal-brief
description: 'Elephant step for Tawkeel''s non-code legal tasks. Reads a GitHub issue plus the PRD and project context, writes a self-contained brief, sends it to the right lawyer goldfish agent (lawyer-labor, lawyer-contracts, lawyer-privacy), and checks the report. Use when a developer types /legal-brief #<issue> or /legal-brief SCRUM-<n>, or asks for a lawyer pre-review of eval questions, templates, clauses, terms or the privacy notice.'
disable-model-invocation: true
---

# Legal brief (the elephant)

`/legal-brief #<issue>` turns one non-code legal ticket into a pre-review that a real lawyer can check in one short session. A plain number is a GitHub issue number. An old key still works: `/legal-brief SCRUM-<n>` finds the issue whose title starts with `SCRUM-<n>:`.

**File names** use `<key>`: the old key when the issue title has one (`SCRUM-525`), otherwise `issue-<issue>`. That way new files sit next to the older ones for the same ticket.

This follows the Elephant-Goldfish model. **You are the elephant:** you hold the context and write the brief, but you don't review the law yourself. **The goldfish** are the agents in `.claude/agents/lawyer-*.md`. Each starts empty, reads only the brief, writes one report and ends.

Write in simple, plain English. The rules in `docs/legal/goldfish-rules.md` bind the goldfish, and they bind you too.

## What the output is, and what it is not

A goldfish report is a **pre-review**. It makes the real lawyer's session fast; it does not replace the lawyer. So:
- never set `lawyer_verified` to true, mark a ticket Done because of a goldfish report, or call any text "lawyer-approved";
- tickets whose acceptance criteria say "with a lawyer" or "agreed with a lawyer" stay open until a real lawyer has answered the report's questions.

## 1. Read the ticket and what it points to

Tickets live only on GitHub (`Tawkeel-Graduation-project/Tawkeel-V1.0`); the team stopped using Jira. Use `gh`:

```bash
gh issue list --state all --search "SCRUM-<n> in:title" --json number,title --jq '.[] | select(.title | startswith("SCRUM-<n>:"))'   # old key to issue
gh issue view <issue> --json number,title,body,assignees,labels,state,comments
gh api repos/Tawkeel-Graduation-project/Tawkeel-V1.0/issues/<issue>/parent --jq '"#\(.number) \(.title)"'                     # 404 = no parent
gh api repos/Tawkeel-Graduation-project/Tawkeel-V1.0/issues/<issue>/dependencies/blocked_by --jq '.[] | "#\(.number) \(.state) \(.title)"'
```

Read the ticket with its comments, its parent story and epic, the issues it links to, and the PRD section (`documents/Tawkeel PRD v0.4.md`). Then read the context the job needs (`context.md`, `docs/`).

**Only change tickets assigned to the developer running this skill.** Comments on other people's tickets are fine.

Stop and ask if the ticket is a code ticket (send them to `/work-ticket`), or if it has no clear question for a lawyer.

## 2. Pick the goldfish

| The job is about | Goldfish |
|---|---|
| labour law: eval questions, article mapping, sample answers, intake conversations, corpus coverage (e.g. SCRUM-421, 423, 583, 420, 574) | `lawyer-labor` |
| templates, clauses, drafting facts, contract review wording (e.g. SCRUM-589, 594, 512, 514) | `lawyer-contracts` |
| terms, privacy notice, consent texts, data handling (e.g. SCRUM-525) | `lawyer-privacy` |

If a job covers two areas, write **two briefs** and send them to two goldfish. Do not give one goldfish both. Big inputs (e.g. all 35 eval questions) are split into batches of about 10–12 items: one brief and one goldfish run per batch, run in parallel.

## 3. Write the brief

Path: `docs/legal/briefs/<key>[-<batch>].md`. The goldfish sees **nothing else**, so the brief must stand alone:

```markdown
# Brief: <key> — <title>
Goldfish: lawyer-<area>
Output: docs/legal/reviews/<key>[-<batch>]-<area>.md

## The question
<one paragraph: what the real lawyer needs to decide, in plain words>

## Context
<what Tawkeel is, in 3 lines; who uses this content and how; the decisions already made that matter here (e.g. Law 14/2025 replaces 12/2003; client text goes to OpenAI only after redaction; hosting in Egypt)>

## Inputs (read only these)
- <path> — <what it is> (<which lines or ids, if a batch>)
- Law 14/2025 text: <path or URL, or "not in the repo yet — see rule 4">

## What to check
<the checklist from the goldfish's area, cut to this job>

## Done when
<the ticket's acceptance criteria, rewritten as what the report must contain>
```

Put the decisions and facts in the brief itself. Don't write "see the PRD": the goldfish can't see what you've read.

## 4. Send it

Call the Agent tool with `subagent_type` set to the goldfish name and a prompt that is **only**: `Your brief is docs/legal/briefs/<file>.md`. Don't add any context, because that would break the model. Run batches in parallel.

## 5. Check the report (fresh eyes)

Read each report and check:
- the header says it is an AI pre-review;
- every legal claim has a source, and no Law 14/2025 article number appears without a confirmed source. Open two or three cited articles yourself to spot-check them;
- nothing outside the report file was changed (`git status`);
- it answers the brief's "Done when".

If a report fails, write the problems into a short `## Fix` section at the end of the brief and send the **same brief** to a **new** goldfish. Don't continue the old one.

## 6. Hand over

- Combine batch reports into one `docs/legal/reviews/<key>-summary.md`: all findings, and **one** numbered list of questions for the real lawyer, with duplicates removed.
- If the ticket is the developer's own, comment on the issue (`gh issue comment <issue>`) with the summary path and the number of open lawyer questions. Leave its status as it is.
- Report to the developer in five lines at most: what was reviewed, the main problems, how many questions are waiting for the lawyer, the file paths, and which ticket the lawyer session belongs to (e.g. SCRUM-436, SCRUM-446).
