---
name: legal-brief
description: Elephant step for Tawkeel's non-code legal tasks. Reads a Jira ticket plus the PRD and project context, writes a self-contained brief, sends it to the right lawyer goldfish agent (lawyer-labor, lawyer-contracts, lawyer-privacy), and checks the report. Use when a developer types /legal-brief SCRUM-<n>, or asks for a lawyer pre-review of eval questions, templates, clauses, terms or the privacy notice.
disable-model-invocation: true
---

# Legal brief (the elephant)

`/legal-brief SCRUM-<n>` turns one non-code legal ticket into a pre-review that a real lawyer can check in one short session. A plain number means `SCRUM-<n>`.

This follows the Elephant-Goldfish model. **You are the elephant:** you hold the context and write the brief, but you don't review the law yourself. **The goldfish** are the agents in `.claude/agents/lawyer-*.md`. Each starts empty, reads only the brief, writes one report and ends.

Write in simple, plain English. The rules in `docs/legal/goldfish-rules.md` bind the goldfish, and they bind you too.

## What the output is, and what it is not

A goldfish report is a **pre-review**. It makes the real lawyer's session fast; it does not replace the lawyer. So:
- never set `lawyer_verified` to true, mark a ticket Done because of a goldfish report, or call any text "lawyer-approved";
- tickets whose acceptance criteria say "with a lawyer" or "agreed with a lawyer" stay open until a real lawyer has answered the report's questions.

## 1. Read the ticket and what it points to

Use the Atlassian (Jira) MCP tools (site `nouramshousha.atlassian.net`, project `SCRUM`). Read the ticket, its parent story and epic, its links and comments, and the PRD section (`documents/Tawkeel PRD v0.4.md`). Then read the context the job needs (`context.md`, `docs/`).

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

Path: `docs/legal/briefs/SCRUM-<n>[-<batch>].md`. The goldfish sees **nothing else**, so the brief must stand alone:

```markdown
# Brief: SCRUM-<n> — <title>
Goldfish: lawyer-<area>
Output: docs/legal/reviews/SCRUM-<n>[-<batch>]-<area>.md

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

- Combine batch reports into one `docs/legal/reviews/SCRUM-<n>-summary.md`: all findings, and **one** numbered list of questions for the real lawyer, with duplicates removed.
- If the ticket is the developer's own, comment on it with the summary path and the number of open lawyer questions. Leave its status as it is.
- Report to the developer in five lines at most: what was reviewed, the main problems, how many questions are waiting for the lawyer, the file paths, and which ticket the lawyer session belongs to (e.g. SCRUM-436, SCRUM-446).
