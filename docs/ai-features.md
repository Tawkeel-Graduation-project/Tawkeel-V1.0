# Core AI features (SCRUM-448)

What each core AI feature does, what drives it, how it is tested and where it falls short. Checked against `main` on 26 December 2026. **Pending merge** marks anything that still sits in an open pull request; it is not in `main`, so don't rely on it yet.

| Feature | Uses a model? | Latest measured result |
|---|---|---|
| [Legal assistant](#1-legal-assistant) | Yes, plus an embedding model | Right article in the top 5 for 34 of 35 questions, in the top 3 for 32 of 35 |
| [Intake agent](#2-intake-agent) | Yes, to read answers and write the summary | None yet (SCRUM-430 is in progress) |
| [Lawyer matching](#3-lawyer-matching) | No, fixed rules | Not a scored feature; checked by scenario tests |
| [Redaction](#4-redaction) | No, fixed rules | 31 of 40 texts with identifiers still show at least one |
| [Workflow](#5-workflow-from-question-to-case) | No, fixed rules | Not a scored feature; checked by transition tests |

Details live elsewhere and are linked, not repeated: running and tuning the models in [ai.md](ai.md), every setting in [configuration.md](configuration.md), screens and API calls step by step in [integration-plan.md](integration-plan.md), attack tests in [security-findings-report.md](security-findings-report.md).

## 1. Legal assistant

### What it does

It answers a labour-law question in Arabic using only the articles it finds, and cites them. When it finds nothing close enough, it says so instead of guessing.

```mermaid
flowchart TD
    Q[Question] --> E[Embed the question]
    E --> R[Find the 3 closest articles]
    R --> C{Best score at least 0.40?}
    C -- no --> N[No reliable source: the model is not called]
    C -- yes --> S{Saved answer for the same articles?}
    S -- yes --> A[Answer with citations]
    S -- no --> M[Model writes up to 3 sentences from the articles]
    M --> V[Code checks every citation]
    V --> A
```

- **Retrieval:** vector search only, one chunk per article.
- **Citations:** the code, not the model, checks that each sentence cites an article that was found. A sentence that fails is marked «غير موثّقة».
- **Refusal:** it happens in two places. The code refuses below the score threshold, and the model may also answer "no source" or ask one clarifying question.
- **Answer cache:** an answer is saved only if every sentence is supported and neither the question nor the answer contains detected personal details (SCRUM-691). Entries store a SHA-256 hash of the normalized question (never raw question text) and are reused only for the same articles, model and prompt rules, when the hash matches or the embedding is at least 0.95 similar.

### Code and settings

| Part | Code | Settings |
|---|---|---|
| Flow, threshold | `services/rag/chain.py`, `services/rag/chat.py` | `RAG_CHAT_TOP_K`, `RETRIEVAL_MIN_SCORE` |
| Embeddings, search | `services/rag/embedder.py`, `services/rag/retrieval.py` | `EMBEDDING_MODEL`, `EMBEDDING_API_BASE` |
| Writing the answer | `services/rag/fast.py`, `services/rag/prompts.py` | `LLM_PROVIDER`, `LLM_MODEL`, `RAG_CHAT_MAX_CLAIMS`, `RAG_CHAT_SOURCE_CHARS` |
| Citation check | `services/rag/citations.py` | `RAG_REPAIR_ANSWERS` |
| Answer cache | `services/rag/answer_cache.py`, `backend/scripts/warm_answer_cache.py` | `RAG_ANSWER_CACHE`, `RAG_ANSWER_CACHE_PATH`, `RAG_ANSWER_CACHE_SIMILARITY` |
| Loading the law | `backend/scripts/load_corpus.py` | |

Clients use `/client/chat`; guests use `/guest/chat`, which runs the same code.

### How it is tested

- **Automated tests:** `backend/tests/test_rag_*.py`. Refusals are in `test_rag_out_of_corpus.py`, citations in `test_rag_citations.py`, the cache in `test_rag_fast.py`. They use a mock model, so they check our code, not answer quality.
- **Evaluations with real models:**

| What was measured | Script | Result |
|---|---|---|
| Finding the article, Law 14/2025 (SCRUM-282, SCRUM-583; 12 Dec 2026, one local run) | `eval_retrieval.py` | Hit@1 28/35, Hit@3 32/35, **Hit@5 34/35**, MRR 0.862 |
| Answering with the right article supplied (SCRUM-325, `qwen2.5:7b`) | `rag_prompt_eval.py` | Right article cited 20/20; correct refusal 2/5; clarifying question when needed 0/3 |
| Do cited articles support the sentence? (SCRUM-283, a different setup: keyword search and Gemini) | Manual review | 60 of 66 fully supported, 3 partly, 3 not |

Reports: [retrieval-baseline-report.md](retrieval-baseline-report.md), [prompt-eval-report.md](prompt-eval-report.md), [retrieval-and-citations.md](retrieval-and-citations.md).

### Known limits

- **The live chat has never been measured end to end.** Each evaluation covers one part, and the settings differ from the chat's (see [retrieval-and-citations.md](retrieval-and-citations.md#known-limits)).
- **The chat reads 3 articles, so Hit@3 is the number that matters,** not Hit@5.
- **No lawyer has checked the evaluation questions** or their matching articles.
- **The loader still defaults to the repealed Law 12/2003.** Law 14/2025 loads only when its file is named. Making it the default and retiring the old law is **pending merge** (#567).
- **The model prefers answering to refusing.** The score threshold is the real protection against questions we can't answer, and it was calibrated on Law 12/2003 with the Ollama embedder.
- **The citation check looks at the source, not the meaning.** A sentence that reverses its article passes if it cites the right one.
- **Follow-up questions are searched as written,** so «وفي الأسبوع؟» loses its topic. The rewrite step (SCRUM-573) is **pending merge** on its own branch. In a local test of that branch (#580, also **pending merge**), the chat found the right article for 19 of 22 follow-ups, up from 5 of 22.
- **Embeddings depend on the provider.** Vectors from two models can't be compared: changing the embedding model means re-embedding the whole law and measuring the threshold again. In `main`, embeddings work only through an Ollama server. OpenAI embeddings and `load_corpus --replace` are **pending merge** (SCRUM-688, #588).
- **The mock model can't answer.** `LLM_PROVIDER=mock` is the default and is for tests. With an embedding server a close question ends in "could not answer", and without one the assistant is "temporarily unavailable".
- **`gpt-4o-mini` shuts down on 14 January 2027** ([OpenAI deprecations](https://developers.openai.com/api/docs/deprecations)). `OPENAI_MODEL` has no default in `main`, but `.env.example` still shows `gpt-4o-mini` in its price example. A current default is **pending merge** (#588), and nothing has been run against the real OpenAI API yet.
- **Answer cache personal-data coverage depends on the rule-based detector** (SCRUM-691): questions with detected personal details (or explicit self-introductions like `اسمي` / `الاسم:` / `my name is`) skip cache lookup and storage, raw question text is hashed rather than stored, and legacy v1 cache files are deleted at server startup and when the cache is loaded; free-form names without a trigger word are not yet detected by the rule-based detector, though their text is never saved.
- **Small models refuse too much:** `qwen2.5:3b` sometimes says "no source" when the articles do answer.
- **Speed:** 25–30 seconds per answer on a CPU.

## 2. Intake agent

### What it does

After an answer, the client presses «طلب محامٍ». The agent asks short questions in Egyptian Arabic and builds a summary for the lawyer. The model only reads; the code picks the next question and decides what to keep.

```mermaid
flowchart TD
    M[Client's message] --> D{Client says they are done?}
    D -- no --> X[Model extracts fields]
    X --> G[Code drops anything the client didn't say]
    G --> F{Finished?}
    F -- no --> Q[Next fixed question]
    Q --> M
    F -- yes --> S{Did the model work this turn?}
    S -- yes --> W[Model writes the summary, code checks its quotes]
    S -- no --> B[Fallback summary]
    D -- yes --> B
    W --> R[Client reviews, edits, approves]
    B --> R
```

- **Fields:** seven required (what happened, case type, parties, dates, urgency, city, budget) and three optional (documents, deadlines, preferred times). The case type is worked out, never asked.
- **Follow-ups:** a missing required field is asked at most twice, an optional one once. Labour cases get their own wording for some questions.
- **Ending:** all fields are settled, the client says they are done, 15 questions were asked, or 24 hours passed without activity. What happened must be known first; if the client says they are done before that, the agent asks for it again.
- **Summary:** the model rewrites the fields and adds a short overview. A change is kept only with a quote found in the client's own messages. Fields nobody filled show «غير مذكور».
- **Fallback summary:** when the model can't write it, the values collected so far are used as they are, without an overview. Articles cited in the chat are copied in both cases.

### Code and settings

| Part | Code | Settings |
|---|---|---|
| Questions and reading answers | `services/intake/agent.py`, `fields.py`, `niches.py` | `INTAKE_MAX_QUESTIONS`, `INTAKE_ABANDON_AFTER_HOURS` |
| "Did the client say this?" | `services/intake/grounding.py`, `evidence.py` | |
| Summary and its fallback | `services/intake/case_summary.py` | |
| Warnings on doubtful values | `services/intake/validation.py` | |
| Editing and approval | `services/intake/summary.py` | |

The model is the one set by `LLM_PROVIDER`.

### How it is tested

- **Automated tests:** `backend/tests/test_intake_*.py`, with a mock model.
- **Evaluation:** `backend/scripts/eval_intake.py` replays 15 written conversations (`backend/data/eval/intake_test_set.jsonl`) and scores completeness, accuracy, unsupported values and warnings. How to run it: [ai.md](ai.md#evaluating-the-intake-agent).
- **Latest result: none.** The run with a real model is SCRUM-430, still in progress, and no results are in the repository. Numbers from the mock model mean nothing.

### Known limits

- **«خلاص» always gives the fallback summary.** When the client ends with «خلاص», «كفاية» or the "nothing to add" button, the code skips the model for that message, then treats it as if the model had failed. The summary has no overview and no tidied values, even with a healthy model, and the log says `model_unavailable`.
- **The evaluation can hit the same path:** it sends «خلاص» when a test conversation runs out, so those summaries don't show what the model can do.
- **«شركة» can turn a labour case into a commercial one.** If the model gives no case type, the code counts everyday words. «شغال في شركة ورفدوني» is read as commercial: «شركة» is a commercial word, and «ورفدوني» isn't recognized because of its leading و. The client can correct the type in the review, and should, because it decides which lawyers appear.
- **With the mock model** the agent stores each reply under the question just asked and always uses the fallback summary, so details given early (names, dates, papers) are lost.
- **Warnings miss meaning errors.** A wrong name without a number or month isn't flagged, and warnings never block approval.
- **The case types and the labour questions are drafts,** not checked by a lawyer.

## 3. Lawyer matching

### What it does

It lists verified lawyers for an approved summary. There is no model and no paid placement, and the rule is shown on screen.

```mermaid
flowchart LR
    A[Approved summary] --> N[Same specialty]
    N --> B[Lowest fee within budget]
    B --> O[Order: rating, then next free slot]
    O --> W[One line saying why]
```

- **Specialty unknown:** nobody is filtered out, and the list says so.
- **Budget:** read from the client's text by code. If no amount can be read, there is no budget filter. If nobody fits, the three closest lawyers are shown with a note.
- **Order:** highest rating first, unrated last, then the soonest free weekly slot.
- **"Why suggested":** a fixed sentence built from the lawyer's profile, never from the client's text.
- Lawyers who already declined this request are left out.

### Code and settings

`services/matching/`: `rules.py` (filters and order), `budget.py`, `explanation.py`, `service.py`. Free slots come from `services/availability/`. There are no environment settings; the number of nearest lawyers is `NEAREST_COUNT` in `rules.py`.

### How it is tested

- `test_matching_rules.py` and `test_matching_explanation.py`: the rules and the sentence.
- `test_matching_scenarios.py`: readable cases in `backend/tests/data/matching_scenarios.toml`, some also run against PostgreSQL.
- `test_matching_integration.py`: the API and the database.

There is no score, because there is no lawyer-made list of "right" matches to compare with.

### Known limits

- **It is only as good as the summary.** A wrong case type (see «شركة» above) gives the wrong lawyers.
- **Nothing collects ratings yet.** Only the seed accounts have one, and those are invented, so real lawyers are ordered by free slot alone.
- **City and experience don't affect the order.** They only appear in the sentence, so a client may see a lawyer in another city first.
- **Budgets written in words** («ألفين», «خمسمية») aren't read, so the budget is ignored.
- **"Within budget" compares the lowest fee only.** The final fee can be higher.

## 4. Redaction

### What it does

Before text goes to a model outside our servers, identifiers are replaced with placeholders such as `[شخص_1]`. The real values are put back in the reply. A value keeps the same placeholder for the whole conversation.

```mermaid
flowchart LR
    T[Client's text] --> D[Find identifiers]
    D --> P[Replace with placeholders]
    P --> O[Outside model]
    O --> R[Put real values back]
    R --> C[Client]
    P -. encrypted .-> S[(Database)]
```

- It looks for five types: names, phone numbers, emails, national IDs and addresses.
- It applies only to `LLM_PROVIDER=openai`. Local models get the original text, because it stays on our servers.
- If the filter isn't set up or fails, the call is blocked, not sent.

### Code and settings

| Part | Code | Settings |
|---|---|---|
| The gate every OpenAI call passes | `services/llm/outbound.py`, `services/llm/providers/openai.py` | `LLM_ALLOW_UNREDACTED` (development only) |
| Finding identifiers | `services/llm/redaction/detector_rules.py` | |
| Placeholders and restoring | `services/llm/redaction/filter.py`, `store.py` | |
| Encryption of stored values | `services/llm/redaction/crypto.py` | `REDACTION_ENCRYPTION_KEY`, `REDACTION_HMAC_KEY` |

### How it is tested

- **Automated tests:** `test_redaction_*.py`, `test_scrum_483_534_redaction.py`, and the "nothing is sent" cases in `test_openai_provider.py`.
- **Evaluation:** `backend/scripts/eval_redaction.py` on 60 invented texts, 12 Dec 2026:

| Type | Fully hidden |
|---|---|
| National ID | 5 of 5 |
| Phone | 10 of 11 |
| Email | 5 of 6 |
| Name | **7 of 24** |
| Address | **0 of 8** (7 partly) |
| Case number, IBAN, car plate | 0 of 13 (not supported) |

Method and examples: [redaction-test-set.md](redaction-test-set.md).

### Known limits

- **It is not enough yet for real client text.** 31 of the 40 texts with identifiers still showed at least one.
- **Most names get through.** A name is found only after a title or role word («الأستاذ», «المدعي»), so «أنا محمود سعيد» is sent as it is.
- **Adding a name-recognition model** hid all 24 names in the same test (SCRUM-530), but it isn't in the app.
- **Emails at the end of a sentence** are missed. The fix is **pending merge** (#563).
- **Effect on answers:** a small local run on 15 questions found no loss in citing the right article. The report is **pending merge** (#581).
- **The question sent for OpenAI embeddings** goes through the same filter, with the same gaps, once #588 is in (**pending merge**).
- **A legal review** under Egypt's Personal Data Protection Law is still needed before real client text goes to an outside model.

## 5. Workflow: from question to case

### What it does

Fixed rules decide which step can follow which, so neither a model nor a user can skip one. In particular, nothing reaches a lawyer before the client approves the summary.

```mermaid
flowchart TD
    A[Client presses «طلب محامٍ»] --> I[INTAKE: questions]
    I --> S[SUMMARY_REVIEW: client edits]
    S --> P[APPROVED: summary frozen]
    P --> L[Client picks a lawyer]
    L --> T[Request: sent]
    T -- lawyer accepts --> C[Case: open]
    T -- lawyer declines --> L
    I -. idle, nothing told .-> F[failed: start again]
```

Three records carry the journey:

| Record | States | Where the rules are |
|---|---|---|
| Intake workflow, status | `pending` → `running` → `awaiting_approval` → `completed`, or `failed` | `services/workflows/states.py` |
| Intake workflow, phase | `INTAKE` → `SUMMARY_REVIEW` → `APPROVED` | `services/workflows/intake.py` |
| Lawyer request | `sent` → `accepted` or `declined` | `services/requests/states.py` |

- Intake needs at least one saved assistant reply in the chat.
- The client must approve exactly what is stored. If it changed in the meantime, approval is refused.
- One request can be active per intake. After a decline, the client can choose another lawyer.
- The lawyer sees the approved summary, never the chat. The client's name and email appear only after acceptance.
- Status changes are written to the audit log.

### Code and settings

`services/workflows/` (rules and saving), `services/intake/summary.py` (approval), `services/requests/send.py` and `service.py` (send, accept, decline, open the case). Settings: only the two `INTAKE_*` ones above.

### How it is tested

- **Rules:** `test_workflows.py`, `test_request_states.py`, `test_approval_transitions.py`.
- **Steps:** `test_intake_start.py`, `test_intake_summary.py`, `test_request_send.py`, `test_request_respond.py`, `test_case_creation.py`, and their `*_integration.py` versions on PostgreSQL.
- **Frontend and backend agree:** `test_frontend_contract.py`.

### Known limits

- **A request can wait forever.** `cancelled` and `expired` exist in the rules, but nothing sets them. Client cancel and expiry after 48 hours are **pending merge** (#576).
- **Abandoned intakes are closed only when someone opens them again.** There is no background job.
- **Two workflow kinds are defined but unused:** `case_prep` and `scheduling` have rules, and no code starts them.
- **After a failed answer the client can get stuck.** The error card's lawyer button leads to the requests page, which sends them back to the assistant.

## Limits shared by several features

- **Guest question quota is per session.** `main` has rate limits but no quota: the check in `backend/app/guest/quota.py` allows every question. The quota of 3 free questions is **pending merge** (#557). A guest who starts a new session gets a new quota, so only the per-device and per-IP limits on new sessions slow them down.
- **A guest's chat is not carried into a new account.** That is **pending merge** (#569).
- **No fallback when OpenAI is down.** Switching to the local model is **pending merge** (#557).
- **API paths have no version.** Serving them under `/v1` is **pending merge** (#571).
- **Uploaded documents are not used by any feature yet.** The text reader (`services/documents/text.py`, SCRUM-586) is in `main`, but nothing calls it.
- **Arabic PDFs can come out with reversed digits.** In a test PDF made with a browser, «١٢٥٠٠» was read as «٠٠٥٢١» and «٢٤» as «٤٢». Western digits (12500) kept their order, but words around them moved. An amount or date from an Arabic PDF can't be trusted until this is fixed, and the current PDF test uses English text only.
- **Attack tests used a simulated model.** 1 of 54 attacks still worked, but no live model was tested. A run against OpenAI is prepared and **pending merge** (#560).
