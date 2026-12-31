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

**Don't load this file on the shared or demo database yet.** On the local test database it pushes the right labour article out of the chat's sources for 3 of the 35 labour questions. It also does this for 1 of the 23 consumer and personal-data questions. See [Results](#results-2026-12-31).

`backend/data/laws/civil-131-1948.jsonl`: Civil Code 131/1948 (القانون المدني). It has 1,151 records:
- 2 issuing articles
- 1,068 code articles in force
- 81 notices, one per repealed article: 54–80 (associations), 389–417 (evidence) and 747–771 (insurance contracts, repealed by Law 155/2024)

The loader stores 1,073 of them. The 81 notices are nearly identical and could fill the chat's 3 sources, so only the first of each block is loaded (54, 389, 747). It names the whole block. The other 78 carry the flag `not_searchable` and `read_corpus` skips them.

- **Before:** in a test on this database, «إيه أحكام الإثبات في القانون المدني» returned only repeal notices. Ordinary client questions about witnesses, oaths or associations returned none.
- **Now:** that question returns one notice and two other articles (ret-cv24).
- **Cost:** a question that names a skipped article, such as «المادة 60», may not find its notice. The chat has no lookup by article number. When a notice is found, the citation check accepts «المادة 60 ملغاة» with notice 54 as its source, because the notice names the whole block. A claim about what article 60 used to say is still marked unsupported.

### Where the text comes from

- **Not from OCR.** The base is [WIPO Lex EG026AR](https://www.wipo.int/wipolex/en/legislation/details/8362), a compiled text amended up to Law 55/1970.
- **That copy has errors:** lost lines, one missing article (1022), duplicated lines and wrong words. All 1,093 articles were read against a scan of the original Gazette (الوقائع المصرية 108 مكرر (أ), 29-7-1948), which gave 1,366 fixes. Most are spelling, but 240 articles had an error that can change the meaning. Examples:
  - 381 «إذا يبدأ» → «لا يبدأ»
  - 965 «هذا الحق ناشئا عن خطأ جسيم» → «هذا الجهل…»
  - 721 «يجب على المودع عنده أن يحل غيره» → «ليس للمودع عنده…»
  - 761 «فى يجوز» → «فلا يجوز»
  - six articles had lost a «لم»

  Article 227's 7% interest cap was missing.
- **Three words where the Gazette itself has a misprint** are corrected, and flagged `gazette_misprint_corrected_pNN`. The Syrian Civil Code of 1949, which was modelled on this one, has the corrected word in all three:
  - 140(2) prints «نقض الأهلية» → «نقص»
  - 528(3) prints «حجز عليه» → «حجر»
  - 891 prints «توزع فيها» → «نوزع»
- **Three odd phrases are kept.** 475 «عند البيع» is in the Gazette and the WIPO copy, though the other two print «عقد البيع». For the other two phrases, the Gazette, the WIPO copy, mohamyeg.com and the Syrian code all agree: 495(2) «من هذا التعويض» and 680(2) «المدة اللازمة».
- **Changes the copy lacks are added.** None was checked on its Gazette issue; both `text` and `source` name what was read instead.

  | Article | Change | Where it was read |
  |---|---|---|
  | 377(1) | Taxes owed to the State: the text still says 3 years. The note says Law 646/1953 made it 5 | Constitutional Court ruling 100/28, as copied on mohamah.net |
  | 377(2) | 3 years → 5 years, by Decree-Law 106/2011 | The decree, as copied on kenanaonline.com |
  | 502(هـ) | Still in force, except for a parent's gift to their child | Constitutional Court ruling 97/30 (9-10-2021), on [the court's own site](https://www.sccourt.gov.eg/SCC/faces/Rules_Html/12022_30_97_1_2.html) |
  | 747–771 | Repealed by the Unified Insurance Law 155/2024 | Its issuing article 2, as copied on [dostor.org](https://www.dostor.org/4761321) and ghazylaw.com |
  | 874(3) | Repealed by Law 100/1964 | mohamyeg.com |

  An earlier version of this file said 502(هـ) was struck down completely. That was wrong: a gift to a brother, for example, still can't be taken back.

  In 377, 502 and 874 the change comes with an Arabic note that names the paragraph, and the three loaded repeal notices have a note saying where the repeal was read. The notes are inside the text («(ملاحظة: …)»), because the loader keeps only `text`. In 377 and 502 the note comes late, so a short one also opens the text: the chat's citation card shows only the first 300 characters.
- `status` is `compiled_to_1970_plus_later_amendments`. The build scripts and the list of fixes are in Esraa's data-layer repository (`civil_code/`).

### How to load

```
cd backend
uv run python scripts/load_corpus.py data/laws/civil-131-1948.jsonl
```

It takes about 15 minutes on a laptop (Ollama, CPU).

**If an earlier version of this file is already loaded,** that command does nothing: an article already stored is skipped, so the old text and the old repeal notices stay. Use `--replace`, with **all four** files, because it deletes every law that is not in the command:

```
uv run python -m scripts.load_corpus data/laws/labor-14-2025.jsonl data/laws/consumer-181-2018.jsonl data/laws/personal-data-151-2020.jsonl data/laws/civil-131-1948.jsonl --replace
```

It embeds all four files again (about 20 minutes on the same laptop) and swaps them in one step, so a failure keeps the old text.

### Evaluation questions

`backend/data/eval/retrieval_eval_set_civil.jsonl` has 26 questions (`ret-cv01`–`ret-cv26`):
- **What they cover:** capacity, compensation, interest, deposits, sale, lease, gifts, pre-emption and shared buildings. ret-cv23 to ret-cv26 were added after review: associations, guarantees, and two repealed blocks.
- **How they're written:** most are worded the way clients ask («دفعت عربون لشقة وبعدين رجعت في كلامي، العربون بيرجعلي»).
- **Gold articles:** each was chosen by reading the article. Three were widened after the first results, when the reviews found them too narrow: ret-cv02 now also accepts 111, ret-cv19 also accepts 501 and 502, and ret-cv12 also accepts 449, whose paragraph 2 covers a defect that ordinary inspection can't find. The other 19 of the first 22 were not changed.
- **Not lawyer-checked:** all are `lawyer_verified: false`.

### Results (2026-12-31)

The local test database has all four laws (1,521 articles) and uses `snowflake-arctic-embed2`. The Hit@k and Chat views are the same as above.

| Questions | Database | Hit@1 | Hit@3 | Hit@5 | Chat: right article in its 3 sources | Chat sources from another law |
|---|---|---|---|---|---|---|
| Civil Code (26) | 4 laws | 65% | 85% | 88% | 22/26 (85%) | 4 questions |
| Civil Code, first 22, new answers | 4 laws | 64% | 82% | 86% | 18/22 (82%) | |
| Civil Code, first 22, old answers | 4 laws | 55% | 73% | 82% | 16/22 (73%) | |
| Labour 14/2025 (35) | 3 laws | 80% | 91% | 97% | 32/35 (91%) | 1 question |
| Labour 14/2025 (35) | 4 laws | 80% | 91% | 97% | **29/35 (83%)** | **13 questions** |
| Consumer + personal data (23) | 3 laws | 65% | 91% | 96% | 21/23 (91%) | 4 questions |
| Consumer + personal data (23) | 4 laws | 65% | 91% | 96% | **20/23 (87%)** | **9 questions** |

What this shows:

- **The Civil Code score went up because the test changed, not the search.** On the same 22 questions with the old answers it is 16/22, as before.
- **The Civil Code pushes out the right article from other laws.**
  - ret-003 asks about a fixed-term job contract that continued after its end. Civil Code 679 and 680 (the employment contract in the Civil Code) took 2 of the 3 places, and labour art. 88 dropped out.
  - ret-001 lost labour art. 90 to Civil Code 663, after the text was corrected.
  - The same happened to ret-020 (Civil Code 455 and 526) and to ret-p06 (Civil Code 108 and 126).
  - Hit@k for the own law is unchanged, because it scores only that law's chunks.
- **Why:** the Civil Code has 1,068 articles in force, more than twice the other three laws together. It also covers employment contracts, sale and liability in general terms.
- **Fix before loading it for users:** the chat needs to keep to the law the question is about, either by filtering on the law or by routing the question first. That is not built here.
- **Civil Code misses:**
  - Three questions miss even in the top 5:
    - cv02: a 19-year-old signing a sale (art. 44 says "سن الرشد")
    - cv05: a neighbour's dog (art. 176 says "حارس الحيوان")
    - cv15: the landlord won't fix the roof (art. 567)

    Their wording is the client's, and the articles don't use it.
  - cv16 has the right article at rank 4, so it is not among the chat's 3 sources.
  - cv05 was refused (best score 0.32).
  - cv12 (a hidden defect in a car) counts as found because of art. 449, about notifying the seller. Art. 447, the warranty itself, is not in its top 5.

Full output: `backend/data/eval/results/retrieval_*_4laws.json`.

### Limits

- **The text may still have a few errors.** Every article was read against the 1948 Gazette scan on 2026-12-30, by Claude on the page images, not by a person.
  - A second read of 84 random articles found one small grammar slip and no error in meaning. The same reader did both reads.
  - The review of this PR caught two errors in meaning that the full read had missed (445 «حق الارتفاع» → «حق الارتفاق», and 773 «من الحائز» → «من الجائز»), so a few more like them are likely.
  - After that, the file was compared again with mohamyeg.com, and 865 articles with the Syrian code. Nothing beyond the words above was found. The other articles, mostly on mortgages, have no such second check, and mohamyeg.com shares many of the copy's errors.
- **Amendments:** none was read in the Gazette (see the table above). The laws named for 54–80 and 389–417 (384/1956 and 25/1968) come from mohamyeg.com. The changes were compared with a legal website's list ([sadaalqanun.com](https://sadaalqanun.com)), but no official list was found, so more may be missing.
- **377(1) shows the old 3 years** with a note under it. The sites that give the 1953 wording don't agree on which paragraph it replaced, so it was not copied.
- **Insurance questions** now need Law 155/2024, which is not in the corpus.
- **Other laws:** the rent laws and Labour Law 14/2025 override parts of the Civil Code, and its text does not say so. The chat could quote a Civil Code lease or employment rule that doesn't apply.
- **No lawyer checked the text, and none agreed to the choice of laws.** SCRUM-510 says the laws are "agreed with a lawyer". We have no record of that, so it is still open. Rent and commercial laws are the ticket's other parts.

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

- **Where Law 10/2004 moved the case to the family court**, the article has a note that says so: 11 مكررا ثانيا of 25/1929, and issuing art. 1 and arts 3, 6, 9, 10, 11, 24, 33, 56, 62 and 63 of 1/2000.

### Reading remarks

The 14 records with the flag `reading_remark`, and what was doubtful in the scan:

| Article | What the scan shows, and how it was read |
|---|---|
| 25/1920 art. 1 | Printed «منسوب بإساءة استعمال الحق»; read as «مشوب» |
| 25/1929 art. 8 | Printed «بحث الحكمين» and «ويخطر المحكمة»; read as «بعث» (as in art. 6) and «وتخطر» |
| 25/1929 art. 11 | Printed «وتبين لهما»; read as «وتبين لها» (the court) |
| 25/1929 art. 15 | Faded print; a few letters read from context |
| 25/1929 art. 19 | Faded print; a few letters read from context |
| 25/1929 art. 20 | Printed «ون علت»; read as «وإن علت» |
| 25/1929 art. 24 | Faded print; a few letters read from context |
| 77/1943 art. 8 | Printed «الأخوات لأب الأم» without the comma, and no comma after «الزوج»; both added |
| 77/1943 art. 27 | Printed «أعلى منهما»; read as «أعلى منها» (the son's daughter) |
| 77/1943 art. 31 | Fourth group printed «وبنات أبنائه»; read as «وبنات أبنائهم» as in the second and sixth groups |
| 77/1943 art. 36 | Printed «وما صاب»; read as «وما أصاب» |
| 77/1943 art. 39 | Printed «مورث أمة»; read as «مورث أمه» |
| 77/1943 art. 40 | Printed «معتقة»; read as «معتقه» |
| 1/2000 art. 19 | Printed «فإن اختلف»; read as «فإن اختلفا» |

### Code changes

- **Notes are never cut** (`services/rag/notes.py`). The prompt keeps every «(ملاحظة: …)» whole, on top of `RAG_CHAT_SOURCE_CHARS`, and the API returns them whole in their own field (`citations[].notes`), apart from the law's text (`excerpt`). The source panel shows them outside the quote, as our notes, and an article with a note no longer gets the «تشريع ساري» badges. A repealed article has no quote at all. Before this, the chat could present a rule that a court struck down as current law.
- **A list stays with the line that introduces it** in the shortened article, such as the order of custody in art. 20. Of a numbered list, the first item stays with that line. If the list opens the article, it stays only when it takes half of the space or less, so it can't push out the sentence that answers the question.
- **The citation check** (`services/rag/citations.py`):
  - «18 مكررا ثالثا» is its own article, not article 18. «18 مكرر (ثالثا)» and «18 مكرر 3» are read as the same article. A suffix it doesn't know («18 مكررا (أ)») never passes for «18 مكررا».
  - When a claim names the law too, the law must match the source's. «المادة 18 من القانون رقم 1 لسنة 2000» is marked unsupported if the source is article 18 of Law 25/1929.
  - An article of another law is accepted when the claim names that law and the cited text points to the same article, as the notes do («المادة 14 من القانون رقم 10 لسنة 2004»). «المادة 14» alone is still marked unsupported, and so is an article of the law's executive regulations («المادة 14 من اللائحة التنفيذية للقانون…»).
- `load_corpus.py` drops the heading line of «مكررا» articles too, as it does for the others.
- `eval_retrieval.py` scored «18 مكررا» as article 18. Now each «مكررا» article is its own article, read by the same function as the citation check. The other question sets have none, so their numbers don't change.
- `eval_retrieval.py` also reports how often the answer is still in the shortened article. Each question's `answer_text` holds the words that answer it.

### Results (2026-12-31)

`backend/data/eval/retrieval_eval_set_personal_status.jsonl` has 27 questions (`ret-ps01`–`ret-ps27`), most in client wording. Each right article was chosen by reading it, before any results. ret-ps27, on proving an oral divorce (1/2000 art. 21), was added after review: its answer is in our note on the court ruling. All are `lawyer_verified: false`.

"8 laws" is labour, consumer, personal data and these five. "9 laws" adds the Civil Code.

| Questions | Database | Hit@1 | Hit@3 | Hit@5 | Chat: right article in its 3 sources |
|---|---|---|---|---|---|
| Personal status (27) | 8 laws | 70% | 81% | 96% | **16/27 (59%)** |
| Personal status (27) | 9 laws | 70% | 81% | 93% | 15/27 (56%) |
| Labour 14/2025 (35) | 3 laws → 8 laws | 80% | 91% | 97% | 32/35 → 32/35 |
| Consumer + personal data (23) | 3 laws → 8 laws | 65% | 91% | 96% | 21/23 → 21/23 |
| Civil Code (26) | 4 laws → 9 laws | 65% | 85% | 88% | 22/26 → 22/26 |

What this shows:

- **These laws don't hurt the others.** No labour, consumer, personal data or Civil Code question lost its article. In 5 labour questions a personal status article took one of the chat's 3 places, but never the right article's.
- **The chat answers too few personal status questions.** Of its 11 misses:
  - **7 are refused**, because the best score is below 0.40. In 4 of them the right article was already in the top 3 (ps07, ps09, ps15, ps16). The questions are in dialect («جوزي اتجوز عليا») and the articles in formal Arabic.
  - **4 are not refused, but other articles come first.** In ps03, ps17 and ps19 they come mostly from other laws, because the subject is spread over five laws. In ps20 they are neighbours of the right article (73, 74 and 75 before 72).
- **Raising `RETRIEVAL_MIN_SCORE` to 0.43 (#567) would make it slightly worse:** 9 refused and 15/27. That value was measured on labour questions only.
- **Hit@k looks inside the right law only,** so it is higher than what the chat gets. It is not an upper limit either: it filters a limited list of nearest articles from all laws, so some questions had fewer than 5 to score (ps16 had 2). A search inside one law could do better.

- **When the chat finds the article, the answer reaches the model:** in all 16 found questions (8 laws). Before lists were kept with their lead-in, ps02 (who has custody after the mother) lost its list.

These numbers are from the re-run on 31-12-2026, after the note on art. 33 and ret-ps27 were added. On the first 26 questions no score changed (15/26 and 14/26).

Full output: `backend/data/eval/results/retrieval_*_8laws.json` and `retrieval_*_9laws.json`.

### Limits

- **Don't load for users yet:** 59% is low, the model can state a struck-down rule (below), and the bill may replace the laws.
- **3 مكررة of 25/1920 may not be in force.** Law 25/1929 doesn't list it among the repealed articles, but its art. 18 covers the same subject. The record says both; keeping it is our reading.
- **The list of amendments and rulings may be incomplete.** It comes from web searches and manshurat's pages, not an official register.
- **Marriage and divorce rules here are for Muslims.** Law 1/2000 (issuing art. 3) sends non-Muslim couples of the same sect to their own rules. Those are not included, and the chat would not know to say so.
- **Not included:** wills (71/1946), guardianship of property (119/1952) and ministers' decisions.
- **The model can still state a rule that a court struck down.** The ruling is now in the prompt and on the citation card, but the local models ignore it. In a small check (30-12-2026, the right article given, no search):
  - Grandparents' visits (art. 20): `qwen2.5:7b` still gave the struck-down limit. `qwen2.5:3b` answered about custody instead.
  - Proving an oral divorce (1/2000 art. 21): `qwen2.5:3b` still gave the struck-down rule.
  - With `qwen2.5:3b`, putting the notes first and adding a rule to the prompt didn't fix it, so neither was kept.

  The safe fix is for the app itself to show the ruling next to the answer. That is not built.
- **Two articles of 1/2000 still name the old courts with no note** (all 80 were searched again on 31-12-2026, after art. 33 was found without one): art. 34 (the judge who permits entering a home) and art. 53 (deadlines that differ by court). Law 10/2004 doesn't say how they apply in the family court.
- `ret-ps19` is worded badly («طليقي معاه حكم نفقة» should say the wife holds the judgment). It was left as it is, because the results were already in.
- **No lawyer checked the text, and none agreed to these five laws** or to leaving out wills and guardianship of property. SCRUM-510 says "agreed with a lawyer". We have no record of that, so it is still open.
