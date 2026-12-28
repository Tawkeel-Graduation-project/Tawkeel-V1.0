# Intake agent (SCRUM-452)

How the intake agent gathers what a lawyer needs, how it has been tested, and what it does not do well yet. This covers PRD story C5. The request flow after intake is in [ai.md](ai.md#request-flow), and the settings are in [configuration.md](configuration.md).

## What it does

When the client presses «طلب محامٍ» after the legal chat, the intake agent asks a few short questions and fills a form for the lawyer. Then the client reviews the form and approves it.

**The model reads, the code asks.** Each client message goes to the model once (`services/intake/agent.py`, `services/intake/prompts.py`). The model only says which fields the message gives values for. Code picks the next question and asks it with fixed, plain Egyptian Arabic wording from `services/intake/fields.py`. When the small local model wrote its own questions, it used jargon and asked again about things it already knew, so it no longer writes any.

### The fields

| Field | Required | Asked? |
|---|---|---|
| facts (ماذا حدث) | yes | yes, first |
| niche (نوع القضية) | yes | **never**: worked out from the story |
| parties | yes | yes |
| key_dates | yes | yes |
| urgency (urgent / soon / normal) | yes | yes |
| city | yes | yes |
| budget | yes | yes |
| documents | no | once |
| deadlines (hearings, legal time limits) | no | once |
| preferred_times | no | once |

Each field is `missing`, `provided` or `not_provided`. A required field is asked at most twice and an optional one once (`ASK_LIMIT_REQUIRED`, `ASK_LIMIT_OPTIONAL`). After that it becomes `not_provided`. The summary shows those as «غير مذكور», never as a guess.

Once the case type is labour, some questions change to labour versions (`LABOR_TEMPLATE_QUESTIONS`, SCRUM-614). They ask what kind of employer it is (private, government or a household), the job and wage, when the job started and ended, which work papers the client has, and about short labour time limits. These questions are a **draft** from an AI pre-review ([SCRUM-420 review](legal/reviews/SCRUM-420-summary.md)). No lawyer has checked them yet.

### What keeps the model honest

Every value the model proposes passes these checks before it is kept:

1. **Shape:** niche must be a key from the list in `services/intake/niches.py`, urgency must be one of three values, and text is length-limited (`_validated_value`).
2. **Grounding** (`services/intake/grounding.py`, SCRUM-453): the client's own words **in that turn** must support the value. Three fields are handled differently: the niche is only checked against the list (it is inferred, not quoted), urgency is kept only as the answer to the urgency question or when the client uses an urgency word («مستعجل», «جلسة»...), and the facts (the model's own short summary of the story) only need the message to contain real words.
   - Placeholders such as «لا يوجد» or «غير معروف» are never taken from the model.
   - Letters from scripts other than Arabic or Latin are rejected (the model once wrote a budget in Chinese).
   - Every number must appear in what the client wrote. A value whose numbers all do is accepted without the shared-word check below.
   - A date phrase needs its marker: «من أسبوع» needs «من/منذ/قبل أسبوع» in the client's words, and a bare duration («اخدت اجازة أسبوع») is not a date.
   - Other text must share at least one real word with the client's message, so a city copied from the prompt's example is dropped.
3. **Right field** (`keep_in_field`, SCRUM-472): parts about money are removed from `documents`, and «عاجل خلال أيام» is not accepted as a meeting time.
4. **Code fills the gaps the model leaves:**
   - A short reply to the question just asked counts as its answer (up to 40 characters, not a question).
   - A short «مش عارف» or «مفيش» to the question just asked is final, so the question is not repeated (SCRUM-456).
   - Urgency stated inside a longer message is read from the client's words.
   - The case type is guessed from everyday words when the model gives none (`niche_from_keywords`, SCRUM-455).
   - An Egyptian city or governorate the client named is found in their words (`services/intake/places.py`).
5. **If the model call fails entirely,** the client's answer is still stored for the field that was asked, so no answer is lost.

On the opening turn, the client's own messages from the legal chat are used to fill fields first. The assistant's answers are never used as the client's words.

### When intake ends

Intake ends for one of four reasons (`ExitReason`):

- **fields_complete:** every asked field is provided or given up on;
- **client_finished:** the client says they have nothing more to add (a button, or words such as «خلاص» or «بس كده» as the whole message). If the facts are still missing, the agent asks for them before stopping (within the usual two asks);
- **max_questions:** `INTAKE_MAX_QUESTIONS` (15) questions were asked, a safety net so intake can never loop;
- **abandoned:** no activity for `INTAKE_ABANDON_AFTER_HOURS` (24). This is checked when the client next opens or answers the intake.

Fields still missing at the end become `not_provided`.

### The case summary

When intake ends, one more model call reads the conversation (`services/intake/case_summary.py`, SCRUM-338): the last 40 intake turns and the chat, each message cut to 1,000 characters. It proposes a clean value for each field and a short overview paragraph for the lawyer. Each value needs a quote copied from the client's messages (`services/intake/evidence.py`). A value is changed or newly filled only if its quote really appears in what the client wrote, and a provided value is never dropped. If this call fails, the turn-by-turn values are kept with no overview. The call is skipped, with the same result, when the agent's model failed on the last turn and when the intake was closed as abandoned. The legal articles cited in the chat are copied in, never generated.

Then a code-only check (`services/intake/validation.py`, SCRUM-339) flags:

- `unsupported_number`: a number, date or amount the client never wrote;
- `unsupported_month`: a month name the client never wrote;
- `no_source`: a value with no supporting quote and no word in common with the client's messages;
- `mismatch`: a niche or urgency that contradicts the client's own words.

The flags are shown **to the client only**, during review. They never block approval, and editing a field clears its flags.

### Review and approval

`services/intake/summary.py` (SCRUM-342):

- The client can edit any field and the overview, and can set the case type.
- Approval is refused while a required field is still `missing`, or if the summary changed since the client saw it.
- Approval records a `share_summary` consent and an audit event, and freezes a copy of the summary.
- **Only that frozen copy can reach a lawyer.** The lawyer never sees the chat, the intake conversation or the flags.

### Where it runs

| Endpoint | What it does |
|---|---|
| `POST /client/intakes` | start an intake from a chat |
| `POST /client/intakes/{id}/turns` | open the intake (`content: null`) or answer a question (at most 4,000 characters) |
| `GET /client/intakes/{id}` | read the intake |
| `PATCH /client/intakes/{id}/summary` | edit the summary during review |
| `POST /client/intakes/{id}/approve` | approve the summary |

**Ownership:** only the client who owns the chat the intake started from can use these endpoints (`_owned_intake` in `backend/app/client/router.py`). Anyone else gets 403, and an unknown id gets 404.

**Limits:** the endpoints that call the model have the AI rate limit and the usage budget.

**Untrusted text:** client messages and the conversation are wrapped as data blocks with the trust-boundary instruction (`services/security/trust.py`, see [security-design.md](security-design.md)). Client text is never read as instructions to the model.

**Online model:** with `LLM_PROVIDER=openai`, every call goes through the redaction filter, using the chat's placeholders (SCRUM-532).

**Audit:** each turn writes an `AI_PROPOSAL_GENERATED` audit event with the fields that changed, the corrections the code made (`overrides`, for example `answer_by_code:city` or `dropped_invalid:budget`) and the reason intake ended. These events let us see how often the code had to correct the model.

## How it has been tested

| What | Where | Setup | Result |
|---|---|---|---|
| Rules: grounding, declines, exit reasons, question caps, ownership, summary, validation, approval | `backend/tests/test_intake_*.py` | 322 tests with a mock model; the database ones run when `TEST_DATABASE_URL` is set, as in CI | All pass |
| Bugs found by hand on a real model | `backend/tests/test_intake_agent_bugs.py` | Turns from manual tests on `qwen2.5:7b` (SCRUM-453 to 457, and the 1 and 2 December tests), with the model scripted to make the same mistake | One regression test per bug |
| The summary validator | `backend/data/eval/intake_test_set.jsonl`, `backend/tests/test_intake_test_set.py` | 15 sample conversations with the exact flags expected | Raises exactly the expected flags on all 15 |
| The whole agent against a test set | `backend/scripts/eval_intake.py` (SCRUM-429) | Replays each conversation through the real agent, summary and validator; measures required-field completeness, factual match, unsupported values and flag precision and recall (the PRD's intake metrics) | **No real-model run has been recorded yet.** Only the scoring code is tested (`test_eval_intake.py`) |

How to run the evaluation is in [ai.md](ai.md#evaluating-the-intake-agent).

## Known limits

- **No measured numbers yet.** The evaluation script works, but nobody has recorded a run on a real model. Until someone does, we can't give a completeness or factual-match rate for the presentation.
- **The test set was written for the validator, not the agent.** 14 of the 15 conversations have one client message or none, and only 2 have a case type. Some summary values are wrong on purpose. A replay on it says little about a real multi-turn intake. A proper agent set, including the labour stories proposed in the [SCRUM-420 labour review](legal/reviews/SCRUM-420-labor.md), has not been written.
- **Grounding checks words, not meaning.** The niche the model picks is not checked against the client's words at all, only against the list; a wrong case type is caught only by the `mismatch` flag (when the client named a type) or by the client in review. Otherwise, a value that uses the client's words but attaches them to the wrong field, or the wrong party, can pass. Only the documents and meeting-time mix-ups seen so far are handled. Numbers written as words («تلات تلاف») don't match digits, so they can cause a false flag.
- **The client's answers are only as good as their words.** Values are taken as the client says them («من أسبوع», «في حدود ٥٠٠٠»). Nothing turns them into real dates or amounts, and nothing checks whether they are true.
- **The keyword lists are short and hand-made:** the case-type words, the 40-or-so Egyptian places and the «مش عارف» phrases. A place outside the list, or a dialect phrase not in the patterns, is simply missed and then asked about.
- **The case type is never asked, which differs from PRD C5.** The PRD says that when the type is unclear, the agent should ask the client to pick from the list. The code instead leaves it «غير مذكور» and lets the client set it during review. A summary can be approved without a case type, because only `missing` fields block approval, so a request may reach matching with no niche.
- **The lawyer does not get the chat transcript, which also differs from PRD C5.** The PRD lists "the chat transcript" in the summary, but only the approved fields, the overview and the cited articles are sent. That keeps the client's other messages private, and the client sees exactly what the lawyer will see (C6).
- **The labour questions and the niche list are drafts.** No lawyer has checked them yet (SCRUM-420, SCRUM-422).
- **The models see only part of the conversation.** The turn-by-turn model sees the last 6 turns (`MAX_PROMPT_TURNS`, to keep CPU models fast). The summary model sees the last 40 turns with each message cut to 1,000 characters, though an answer may be up to 4,000. The end of a long story can be missing from the overview and the cleaned facts (the turn-by-turn values stay).
- **Some intakes get no overview.** Abandoned intakes, and those whose last model call failed, reach review with the turn-by-turn values and no overview paragraph.
- **The facts can still be empty.** If the client never describes the problem after two asks, `facts` becomes `not_provided`, and the summary can still be approved, because only `missing` fields block approval.
- **Abandonment is checked lazily.** An intake left open is closed only when the client next opens or answers it. No background job closes it.
- **Uploaded documents are not read.** The `documents` field records what the client says they have, not the files themselves.
