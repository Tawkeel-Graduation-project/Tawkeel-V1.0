# Brief: SCRUM-420 — Interview on intake fields and niches (labour part)
Goldfish: lawyer-labor
Output: docs/legal/reviews/SCRUM-420-labor.md

## The question
Before Tawkeel sends a client's request to a lawyer, an intake assistant asks the client a few questions and builds a summary. The team will interview a real labour lawyer to check that these questions are right for labour cases. We want that interview to be short. So, for the labour niche only, please **pre-fill the answers a labour lawyer would most likely give** to the interview kit, mark each one as a guess for the lawyer to confirm or correct, and **write sharper follow-up questions** so the lawyer only has to answer what is really open.

## Context
- **Tawkeel** is an Egyptian legal-tech graduation project. Clients ask legal questions in Arabic, can request a lawyer, and get matched to lawyers by niche, budget and rating. Lawyers get an inbox of requests and a case workspace.
- **Who uses this content:** the intake assistant asks the client the questions in Egyptian Arabic (the code picks the question, the model only reads the answers). The client reviews and edits the summary before it is sent. The lawyer then sees the summary (niche, urgency, budget, facts, parties, dates, documents, deadlines, preferred times, cited articles, the chat transcript) and decides to accept or decline. Unknown fields are shown as "غير متوفر / not provided" and must never be invented.
- **Decisions already made that matter here:**
  - Egypt's Labour Law **14/2025 replaced Law 12/2003**. The repo only has the old law (12/2003); there is no 14/2025 text in the repo.
  - The niche is never asked directly. It is worked out from the client's story, and the client can change it in the summary review. If unclear, the niche is `unsure` and the client picks one.
  - Required fields are asked in a fixed order until given or declined; optional fields are asked once each.
  - Urgency has three levels: `urgent` (days: a hearing, arrest, eviction or a deadline soon), `soon` (weeks), `normal`.
  - Client text goes to an online model only after redaction. This brief is not about privacy, so leave that aside.
  - The interview's final decisions are recorded later in SCRUM-422. Your report is a pre-review only.
- **Scope of this run: labour only.** Other niches (personal status, criminal, civil, commercial, real estate, administrative, economic, tax and customs, intellectual property) are out of your lane. Just list them as "still needs a real lawyer" (see the checklist).

## Inputs (read only these)
- `docs/legal/inputs/SCRUM-420-kit.md` — the interview kit, in Arabic. Part 2 = the 10 intake fields, the possibly missing fields and the urgency levels. Part 3 = the niche list. Part 4 = the classification stories (you need **CS-01** and **CS-12** only).
- `services/intake/fields.py` — the 10 fields, which are required or optional, the urgency levels and their Arabic labels, and the exact Arabic questions the client is asked (`TEMPLATE_QUESTIONS`).
- `services/intake/niches.py` — the niche list (keys and Arabic labels).
- `backend/data/eval/intake_test_set.jsonl` — 15 test cases for the intake summary checks. Many are labour stories (IT-01, 02, 07, 09, 10, 11, 14). Use them to see what a labour intake looks like and to suggest new labour test cases.
- `backend/data/labor_law.jsonl` — **Law 12/2003 (repealed)**. Use it only to explain what the old text said, e.g. to show why a field matters.
- Law 14/2025 text: **not in the repo** — see goldfish rule 4. You may look for the official text on the web (government or official gazette sources first) and cite the URL. If you cannot confirm a 14/2025 article, say so and do not guess its number.

## What to check
1. **The 10 intake fields, from a labour lawyer's view.** For each field (`facts`, `niche`, `parties`, `key_dates`, `urgency`, `city`, `budget`, `documents`, `deadlines`, `preferred_times`), pre-fill the kit's four answers as a likely labour-lawyer answer:
   - needed to decide to accept? (required / optional / not needed);
   - is the client question (from `TEMPLATE_QUESTIONS`) clear to an ordinary worker? If not, suggest Arabic wording;
   - is something missing in it for labour cases (e.g. for `parties`: company name, employer size or sector, public or private employer; for `key_dates`: start date, dismissal date; for `documents`: contract, insurance print-out, pay slips, resignation papers)?
   - suggested decision: keep / change / remove.
2. **The possibly missing fields** in the kit (plaintiff or defendant; case already filed, its number and court; another lawyer already on it; the disputed amount; someone detained; earlier rulings). For each one, say whether it matters for labour cases and why, and suggest the Arabic client question. Add any labour-specific field you think is missing (for example: still working or already dismissed, job title and wage, length of service, whether a complaint was filed with the labour office, social insurance status). Where a legal time limit is the reason a field matters, cite the source or say none was found.
3. **Urgency levels for labour cases.** Are three levels enough? Are the current examples (hearing, arrest, eviction, close deadline) the right ones for labour? Suggest labour examples for each level (e.g. a close time limit to complain or sue after dismissal), with sources for any time limit.
4. **The labour niche** (`labor`, «عمل وعمال»). Is the label clear to clients and lawyers? Should it be split or should something be merged into it (e.g. social insurance and pensions, domestic workers, public-sector employees who may go to the administrative courts)?
5. **Story CS-01** («اشتغلت في شركة ٣ سنين ومشّوني من غير إنذار ومش راضيين يدوني مستحقاتي.»): do you agree it is labour? What would a labour lawyer still need to ask?
6. **Story CS-12** (housing provided by the employer; the worker left the job and the employer wants them out): labour or real estate? Give the reasons for both sides, your best guess, and the exact question to put to the lawyer.
7. **New labour test cases:** propose 3–5 short labour stories in Egyptian Arabic (including at least one edge case near another niche) that could be added to the intake test set once a lawyer agrees. Propose them only in the report; do not edit the file.
8. **Other niches:** list the niches outside labour that still need a real lawyer interview, in one line each. Do not review them.

## Done when
The report at `docs/legal/reviews/SCRUM-420-labor.md` follows the goldfish report format and contains:
- a findings table with one row per intake field (10 rows), one per possibly missing field, and rows for urgency, the labour niche, CS-01 and CS-12. Each row has the pre-filled guess, a suggested change, its source, its confidence, and whether it needs the lawyer;
- suggested Arabic wording wherever a client question should change;
- the proposed labour test stories;
- the list of other niches still needing a real lawyer;
- a short, numbered **Questions for the real lawyer** list, written so a labour lawyer can confirm or correct the pre-filled answers in about 10–15 minutes (yes/no or pick-one questions where possible, with an open "why?" only where it matters);
- **What I could not check**, including any Law 14/2025 point you could not confirm.

## Fix
A first report was written to the output path and failed the spot-check. Write a fresh report at the same path (replace that file). It is fine to read the old report to reuse what was right, but fix these points:
1. **Article 167 (resignation) was wrong.** Under Law 14/2025 (Wikisource copy), the employer must decide on a resignation within 10 days of it being submitted, or it is deemed accepted. The worker may withdraw it within 10 days **of the employer's notice that it was accepted** («خلال عشرة أيام من تاريخ إخطار صاحب العمل بقبول الاستقالة»), and the withdrawal must also be written and approved by the administrative authority. The old report said "withdraw within 10 days" with no starting point. Correct every place this is used: the mapping table, F9, L6, U1, LT-02 and the lawyer questions. Re-check the urgency example "resignation signed in the last few days" against the corrected rule.
2. **The exclusion of state employees and domestic workers is in article 1 of the law body, not in "issuing article 1".** The spot-check could not find the issuing articles on the Wikisource page. Cite it as "Law 14/2025, art. 1", with the exception «وفيما عدا ما ورد بشأنه نص خاص», everywhere the old report said "issuing art. 1".
3. Re-read any other 14/2025 article you rely on for a time limit (149, 150, 156) from the source itself before citing it, and quote its key words, as done for 149.
