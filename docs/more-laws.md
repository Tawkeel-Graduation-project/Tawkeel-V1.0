# More laws in the chat: Consumer Protection and Personal Data (SCRUM-510, part 1)

SCRUM-510 asks for laws beyond labour, so the assistant isn't labour-only. This first part covers the two laws already read from the Official Gazette and in `backend/data/laws/`:

| Law | File | Articles |
|---|---|---|
| Consumer Protection Law 181/2018 (قانون حماية المستهلك) | `consumer-181-2018.jsonl` | 81 (5 issuing + 76) |
| Personal Data Protection Law 151/2020 (قانون حماية البيانات الشخصية) | `personal-data-151-2020.jsonl` | 56 (7 issuing + 49) |

The Civil Code is part 2, [below](#civil-code-scrum-510-part-2). Personal status, rent and commercial laws are **not done**.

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
2. The other laws in the ticket: personal status, rent and commercial laws.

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
- **No lawyer checked the text, and none agreed to the choice of laws.** SCRUM-510 says the laws are "agreed with a lawyer". We have no record of that, so it is still open. Personal status, rent and commercial laws are the ticket's other parts.
