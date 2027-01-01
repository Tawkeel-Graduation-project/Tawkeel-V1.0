# Law text from the Official Gazette (OCR output)

Three Egyptian laws, one JSON object per article. The text was read from Official Gazette (الجريدة الرسمية) pages with Chandra OCR 2, then corrected and split by article. How the OCR engine was chosen and checked: [`docs/ocr-findings.md`](../../../docs/ocr-findings.md).

| File | Law | Gazette issue | Records | Flagged |
|---|---|---|---|---|
| `labor-14-2025.jsonl` | Labour Law 14/2025 | 18 (continued), 3 May 2025 | 311 (13 issuing + 298) | 11 |
| `personal-data-151-2020.jsonl` | Personal Data Protection Law 151/2020 | 28 bis (هـ), 15 Jul 2020 | 56 (7 issuing + 49) | 3 |
| `consumer-181-2018.jsonl` | Consumer Protection Law 181/2018 | 37 (continued), 13 Sep 2018 | 81 (5 issuing + 76) | 5 |

## Status

- **The chat uses `labor-14-2025.jsonl`.** `scripts/load_corpus.py` loads it by default and then deletes the repealed Law 12/2003 (SCRUM-508). `backend/data/labor_law.jsonl` (Law 12/2003) is kept only for the old evaluations: load it with `load_corpus data/labor_law.jsonl --keep-repealed` (without the flag the script refuses); the retrieval eval for Law 14/2025 uses `retrieval_eval_set_law14_2025.jsonl`. The other two laws are not loaded yet.
- **The labour file was checked in full** (11 Dec 2026): every word and number was compared with the text inside the Gazette PDF, and each difference was checked on the page image. About 547 OCR mistakes were fixed, in 207 of the 311 records.
- **The other two files were checked only by sample,** because their PDFs have no usable text to compare with. They probably still have OCR mistakes.
- **Not checked by a lawyer.** Check any quote against the Gazette page.
- **Sources and usage terms:** see [`docs/law-sources.md`](../../../docs/law-sources.md).
- Later amendments to these laws are not included.

## Fields

- `id`: unique, for example `labor-14-2025-…`.
- `part`: `promulgation` (issuing articles, مواد الإصدار) or `code` (the law itself). Article numbers repeat between the two, so always use `part` with `article_id`.
- `article_id`, `text`, `page_start`: the article number, its text and the Gazette page image it starts on.
- `flags`: not empty when the record needs a human check.
- `law_date`, `gazette_date`: the date of the law and the date it was published.
- `status`: `as_published`.

`scripts/load_corpus.py` reads these records directly (`gazette_article`): the source is the law's Arabic name and number, with « (مواد الإصدار)» added for issuing articles.
