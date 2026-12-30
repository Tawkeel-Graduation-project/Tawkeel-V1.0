# More laws in the chat: Consumer Protection and Personal Data (SCRUM-510, part 1)

SCRUM-510 asks for laws beyond labour, so the assistant isn't labour-only. This first part covers the two laws already read from the Official Gazette and in `backend/data/laws/`:

| Law | File | Articles |
|---|---|---|
| Consumer Protection Law 181/2018 (قانون حماية المستهلك) | `consumer-181-2018.jsonl` | 81 (5 issuing + 76) |
| Personal Data Protection Law 151/2020 (قانون حماية البيانات الشخصية) | `personal-data-151-2020.jsonl` | 56 (7 issuing + 49) |

The Civil Code is part 2, [below](#civil-code-scrum-510-part-2). The personal status laws are part 3, [at the end](#personal-status-laws-scrum-510-part-3). Rent and commercial laws are **not done**.

## How to load

`scripts/load_corpus.py` already reads these files: law names, issuing articles kept apart as «(مواد الإصدار)». No code change was needed.

```
cd backend
uv run python scripts/load_corpus.py data/laws/consumer-181-2018.jsonl
uv run python scripts/load_corpus.py data/laws/personal-data-151-2020.jsonl
```

Each command only adds articles. It doesn't delete anything; these laws repeal nothing that is loaded.

## Evaluation questions

`backend/data/eval/retrieval_eval_set_consumer_personal.jsonl` has 23 questions: 13 on consumer protection (`ret-c01`–`ret-c13`) and 10 on personal data (`ret-p01`–`ret-p10`).

- 13 come from the Sprint 4 corpus check (`eval/questions.csv`), where Esraa checked each one against its article.
- 10 are new, written the way clients ask («اشتريت حاجة أونلاين ومش عاجباني، ليا حق أرجعها؟»). Each gold article was chosen by reading its text; the `notes` field says what the article says.
- All are `lawyer_verified: false`.

## Results (2026-12-26)

Local database with all three laws loaded (448 articles), `snowflake-arctic-embed2`.

Two views:

- **Hit@k (own law):** the first k chunks of the question's own law, as `eval_retrieval.py` scores since #546.
- **Chat:** what the chat reads: its top 3 chunks from **any** law, refused below `RETRIEVAL_MIN_SCORE` (0.40), then without chunks farther than `RAG_MAX_DISTANCE`, as the chat drops them. `RAG_MAX_DISTANCE` is unset by default, so these runs dropped nothing. This view is new in `eval_retrieval.py`, and it shows when another law takes one of the chat's places.

| Questions | Database | Hit@1 | Hit@3 | Hit@5 | Chat: right article in its 3 sources |
|---|---|---|---|---|---|
| Consumer + personal data (23) | 3 laws | 65% | 91% | 96% | 21/23 (91%) |
| Labour 14/2025 (35) | 3 laws | 80% | 91% | 97% | 32/35 (91%) |
| Labour 14/2025 (35) | Law 14/2025 only | 80% | 91% | 97% | 32/35 (91%) |

What this shows:

- **Loading the two laws doesn't hurt labour questions.** The labour numbers are the same with and without them. In one labour question (ret-004), a personal-data article took the chat's third place, but that question already missed with labour law alone.
- **The new laws are found well.** In 4 of the 23 questions another law's article appears among the chat's 3 sources, but it never pushed the right article out.
- **Two misses:** ret-c13 («الإعلان قال المنتج أصلي وطلع تقليد») found art. 9 only at rank 4. ret-p10 (the penalty for not reporting a breach) found the other penalty articles (36, 37, 41) but not art. 38.
- No question was refused, but one came close: the lowest best score was 0.41, just above 0.40.

Full output: `backend/data/eval/results/retrieval_consumer_personal.json` and `retrieval_law14_2025_three_laws.json`.

## Limits

- **OCR:** these two files were checked by sample only (their PDFs have no usable text layer), so they probably still have OCR mistakes. The labour file was checked in full.
- 23 questions, chosen by one person, not by a lawyer.
- Not checked: answer quality. The prompt has no labour-only wording, so it should work, but no answers were generated for these laws.
- The frontend's mock chat (`frontend/src/lib/chat/mock-stream.ts`) still shows Law 12/2003 replies. It isn't used with the real backend.

## Not done yet

1. Decide with the team whether to load these two laws on the shared database before the January demo. The numbers above say it is safe for labour questions.
2. The other laws in the ticket: rent and commercial laws.

## Civil Code (SCRUM-510, part 2)

**Don't load this file on the shared or demo database yet.** On the local test database it pushes the right labour article out of the chat's sources for 3 of the 35 labour questions. It also does this for 1 of the 23 consumer and personal-data questions. See [Results](#results-2026-12-30).

`backend/data/laws/civil-131-1948.jsonl`: Civil Code 131/1948 (القانون المدني). It has 1,151 records:
- 2 issuing articles
- 1,093 code articles
- 56 records, one per repealed article (54–80 and 389–417), so the citation check can match the article number

### Where the text comes from

- **Not from OCR.** The base is [WIPO Lex EG026AR](https://www.wipo.int/wipolex/en/legislation/details/8362), a compiled text amended up to Law 55/1970.
- **That copy has errors:** lost lines, one missing article (1022), duplicated lines and wrong words. All 1,093 articles were read against a scan of the original Gazette (الوقائع المصرية 108 مكرر (أ), 29-7-1948), which gave 1,365 fixes in 735 articles. Most are spelling, but 237 articles had an error that can change the meaning. Examples:
  - 381 «إذا يبدأ» → «لا يبدأ»
  - 965 «هذا الحق ناشئا عن خطأ جسيم» → «هذا الجهل…»
  - 721 «يجب على المودع عنده أن يحل غيره» → «ليس للمودع عنده…»
  - 761 «فى يجوز» → «فلا يجوز»
  - six articles had lost a «لم»

  Article 227's 7% interest cap was missing.
- **Three changes the copy lacks are added:**
  - 377(2): 3 years → 5 years, by Law 106/2011
  - 502(هـ): struck down by the Constitutional Court, 2021
  - 874(3): repealed by Law 100/1964

  Each comes with an Arabic note that names the paragraph, inside the text («(ملاحظة: …)»), because the loader keeps only `text`.
- `status` is `compiled_to_1970_plus_3_amendments`. The build scripts and the list of fixes are in Esraa's data-layer repository (`civil_code/`).

### How to load

```
cd backend
uv run python scripts/load_corpus.py data/laws/civil-131-1948.jsonl
```

It takes about 15 minutes on a laptop (Ollama, CPU).

### Evaluation questions

`backend/data/eval/retrieval_eval_set_civil.jsonl` has 22 questions (`ret-cv01`–`ret-cv22`):
- **What they cover:** capacity, compensation, interest, deposits, sale, lease, gifts, pre-emption and shared buildings.
- **How they're written:** most are worded the way clients ask («دفعت عربون لشقة وبعدين رجعت في كلامي، العربون بيرجعلي»).
- **Gold articles:** each was chosen by reading the article. The answers were not changed after seeing the results.
- **Not lawyer-checked:** all are `lawyer_verified: false`.

### Results (2026-12-30)

The local test database has all four laws (1,599 articles) and uses `snowflake-arctic-embed2`. The Hit@k and Chat views are the same as above.

| Questions | Database | Hit@1 | Hit@3 | Hit@5 | Chat: right article in its 3 sources | Chat sources from another law |
|---|---|---|---|---|---|---|
| Civil Code (22) | 4 laws | 55% | 73% | 82% | 16/22 (73%) | 3 questions |
| Labour 14/2025 (35) | 3 laws | 80% | 91% | 97% | 32/35 (91%) | 1 question |
| Labour 14/2025 (35) | 4 laws | 80% | 91% | 97% | **29/35 (83%)** | **13 questions** |
| Consumer + personal data (23) | 3 laws | 65% | 91% | 96% | 21/23 (91%) | 4 questions |
| Consumer + personal data (23) | 4 laws | 65% | 91% | 96% | **20/23 (87%)** | **9 questions** |

What this shows:

- **The Civil Code pushes out the right article from other laws.**
  - ret-003 asks about a fixed-term job contract that continued after its end. Civil Code 679 and 680 (the employment contract in the Civil Code) took 2 of the 3 places, and labour art. 88 dropped out.
  - ret-001 lost labour art. 90 to Civil Code 663, after the text was corrected.
  - The same happened to ret-020 (Civil Code 455 and 526) and to ret-p06 (Civil Code 108 and 126).
  - Hit@k for the own law is unchanged, because it scores only that law's chunks.
- **Why:** the Civil Code has 1,093 articles in force, more than twice the other three laws together. It also covers employment contracts, sale and liability in general terms.
- **Fix before loading it for users:** the chat needs to keep to the law the question is about, either by filtering on the law or by routing the question first. That is not built here.
- **Civil Code misses:**
  - Four questions miss even in the top 5:
    - cv02: a 19-year-old signing a sale (art. 44 says "سن الرشد")
    - cv05: a neighbour's dog (art. 176 says "حارس الحيوان")
    - cv12: a hidden defect in a car (art. 447)
    - cv15: the landlord won't fix the roof (art. 567)

    Their wording is the client's, and the articles don't use it.
  - Two more have the right article at rank 4 (cv16, cv19), so it is not among the chat's 3 sources.
  - cv05 was refused (best score 0.32).

Full output: `backend/data/eval/results/retrieval_*_4laws.json`.

### Limits

- **The text may still have a few errors.** Every article was read against the 1948 Gazette scan on 2026-12-30, by Claude on the page images, not by a person.
  - A second read of 84 random articles found one small grammar slip and no error in meaning. The same reader did both reads.
  - The review of this PR caught one error in meaning that the full read had missed (445, «حق الارتفاع» → «حق الارتفاق»), so a few more like it are likely.
- **Amendments:** only three are added. Their list and wording come from a lawyer's website that names the Gazette issues, and those issues were not read. The laws named in the repealed records (384/1956 and 25/1968) come from the same website. The list may be incomplete: the WIPO copy says "amended to 1970" but missed a 1964 change.
- **Other laws:** the rent laws and Labour Law 14/2025 override parts of the Civil Code, and its text does not say so. The chat could quote a Civil Code lease or employment rule that doesn't apply.
- Not checked by a lawyer.

## Personal status laws (SCRUM-510, part 3)

Five laws, 203 records, one per article, with the wording in force:

| File | Law | Records |
|---|---|---|
| `personal-status-25-1920.jsonl` | Law 25/1920, maintenance | 14 (3 repealed) |
| `personal-status-25-1929.jsonl` | Decree-law 25/1929: divorce, custody, missing persons | 32 |
| `personal-status-77-1943.jsonl` | Law 77/1943, inheritance | 51 (2 issuing) |
| `personal-status-1-2000.jsonl` | Law 1/2000, procedure and khul' | 86 (6 issuing) |
| `personal-status-10-2004.jsonl` | Law 10/2004, family courts | 20 (5 issuing) |

**Before loading them, check whether the new personal status law has passed.** A 355-article bill was in parliament and [had not passed on 6 December 2026](https://www.cairomubasher.com/262764). If it passes, most of these files are out of date.

### Where the text comes from

- **Gazette scans from [manshurat.org](https://manshurat.org):** 16 files, the five laws and their amendments. Claude typed the text from the page images. No person has checked it.
- **Check:** each law was compared word by word with copies on law websites, and doubtful differences were settled on the page image.
- **Amendments merged:** the decree-law of 30-5-1926 and laws 25/1929, 100/1985, 33/1992, 91/2000, 4/2005, 140/2017, 215/2017, 219/2017 and 176/2020. Each changed article has an Arabic note inside its text that names the law and its Gazette issue.
- **Three Constitutional Court rulings** are noted the same way. The article keeps its printed wording. The rulings were read on websites, not in the Gazette:
  - 1/2000 art. 21, on proving a divorce ([case 113/26, 2006](https://www.mohamah.net/law/?p=17919))
  - 25/1929 art. 18 مكررا ثالثا, on housing the children ([case 5/8, 1996](https://manshurat.org/node/21740))
  - 25/1929 art. 20, on grandparents' visits ([case 37/33, 2013](https://www.mohamah.net/law/?p=17534))

- **Where Law 10/2004 moved the case to the family court**, the article has a note that says so: 11 مكررا ثانيا of 25/1929, and issuing art. 1 and arts 3, 6, 9, 10, 11, 24, 56, 62 and 63 of 1/2000.

### Code changes

- **Notes are never cut** (`services/rag/notes.py`). The prompt keeps every «(ملاحظة: …)» whole, on top of `RAG_CHAT_SOURCE_CHARS`, and the citation card shows the notes before its excerpt. Before this, the chat could present a rule that a court struck down as current law.
- **A list stays with the line that introduces it** in the shortened article, such as the order of custody in art. 20. Of a numbered list, the first item stays with that line.
- **The citation check** (`services/rag/citations.py`):
  - «18 مكررا ثالثا» is its own article, not article 18.
  - An article of another law is accepted when the claim names that law and the cited text points to the same article, as the notes do («المادة 14 من القانون رقم 10 لسنة 2004»). «المادة 14» alone is still marked unsupported.
- `load_corpus.py` drops the heading line of «مكررا» articles too, as it does for the others.
- `eval_retrieval.py` scored «18 مكررا» as article 18. Now each «مكررا» article is its own article. The other question sets have none, so their numbers don't change.
- `eval_retrieval.py` also reports how often the answer is still in the shortened article. Each question's `answer_text` holds the words that answer it.

### Results (2026-12-30)

`backend/data/eval/retrieval_eval_set_personal_status.jsonl` has 26 questions (`ret-ps01`–`ret-ps26`), most in client wording. Each right article was chosen by reading it, before any results. All are `lawyer_verified: false`.

"8 laws" is labour, consumer, personal data and these five. "9 laws" adds the Civil Code.

| Questions | Database | Hit@1 | Hit@3 | Hit@5 | Chat: right article in its 3 sources |
|---|---|---|---|---|---|
| Personal status (26) | 8 laws | 69% | 81% | 96% | **15/26 (58%)** |
| Personal status (26) | 9 laws | 69% | 81% | 92% | 14/26 (54%) |
| Labour 14/2025 (35) | 3 laws → 8 laws | 80% | 91% | 97% | 32/35 → 32/35 |
| Consumer + personal data (23) | 3 laws → 8 laws | 65% | 91% | 96% | 21/23 → 21/23 |
| Civil Code (22) | 4 laws → 9 laws | 55% | 73% | 82% | 16/22 → 16/22 |

What this shows:

- **These laws don't hurt the others.** No labour, consumer, personal data or Civil Code question lost its article. In 5 labour questions a personal status article took one of the chat's 3 places, but never the right article's.
- **The chat answers too few personal status questions.** Of its 11 misses:
  - **7 are refused**, because the best score is below 0.40. In 4 of them the right article was already in the top 3 (ps07, ps09, ps15, ps16). The questions are in dialect («جوزي اتجوز عليا») and the articles in formal Arabic.
  - **4 are not refused, but other articles come first.** In ps03, ps17 and ps19 they come mostly from other laws, because the subject is spread over five laws. In ps20 they are neighbours of the right article (73, 74 and 75 before 72).
- **Raising `RETRIEVAL_MIN_SCORE` to 0.43 (#567) would make it slightly worse:** 9 refused and 14/26. That value was measured on labour questions only.
- **Hit@k looks inside the right law only,** so it is higher than what the chat gets. It is not an upper limit either: it filters a limited list of nearest articles from all laws, so some questions had fewer than 5 to score (ps16 had 2). A search inside one law could do better.

- **When the chat finds the article, the answer reaches the model:** in all 15 found questions (8 laws). Before lists were kept with their lead-in, ps02 (who has custody after the mother) lost its list.

These numbers are from the re-run after the family court notes were added. No score changed.

Full output: `backend/data/eval/results/retrieval_*_8laws.json` and `retrieval_*_9laws.json`.

### Limits

- **Don't load for users yet:** 58% is low, the model can state a struck-down rule (below), and the bill may replace the laws.
- **3 مكررة of 25/1920 may not be in force.** Law 25/1929 doesn't list it among the repealed articles, but its art. 18 covers the same subject. The record says both; keeping it is our reading.
- **The list of amendments and rulings may be incomplete.** It comes from web searches and manshurat's pages, not an official register.
- **Marriage and divorce rules here are for Muslims.** Law 1/2000 (issuing art. 3) sends non-Muslim couples of the same sect to their own rules. Those are not included, and the chat would not know to say so.
- **Not included:** wills (71/1946), guardianship of property (119/1952) and ministers' decisions.
- **The model can still state a rule that a court struck down.** The ruling is now in the prompt and on the citation card, but the local models ignore it. In a small check (30-12-2026, the right article given, no search):
  - Grandparents' visits (art. 20): `qwen2.5:7b` still gave the struck-down limit. `qwen2.5:3b` answered about custody instead.
  - Proving an oral divorce (1/2000 art. 21): `qwen2.5:3b` still gave the struck-down rule.
  - With `qwen2.5:3b`, putting the notes first and adding a rule to the prompt didn't fix it, so neither was kept.

  The safe fix is for the app itself to show the ruling next to the answer. That is not built.
- **Two articles of 1/2000 still name the old courts with no note:** art. 34 (the judge who permits entering a home) and art. 53 (deadlines that differ by court). Law 10/2004 doesn't say how they apply in the family court.
- `ret-ps19` is worded badly («طليقي معاه حكم نفقة» should say the wife holds the judgment). It was left as it is, because the results were already in.
- Not checked by a lawyer.
