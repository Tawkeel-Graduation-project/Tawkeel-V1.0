# Law text from the Official Gazette (OCR output)

Four Egyptian laws, one JSON object per article. The first three were read from Official Gazette (الجريدة الرسمية) pages with Chandra OCR 2, then corrected and split by article. How the OCR engine was chosen and checked: [`docs/ocr-findings.md`](../../../docs/ocr-findings.md).

| File | Law | Gazette issue | Records | Flagged |
|---|---|---|---|---|
| `labor-14-2025.jsonl` | Labour Law 14/2025 | 18 (continued), 3 May 2025 | 311 (13 issuing + 298) | 11 |
| `personal-data-151-2020.jsonl` | Personal Data Protection Law 151/2020 | 28 bis (هـ), 15 Jul 2020 | 56 (7 issuing + 49) | 3 |
| `consumer-181-2018.jsonl` | Consumer Protection Law 181/2018 | 37 (continued), 13 Sep 2018 | 81 (5 issuing + 76) | 5 |
| `civil-131-1948.jsonl` | Civil Code 131/1948 | 108 bis (أ), 29 Jul 1948 | 1,151 (2 issuing + 1,068 + 81 repealed) | 800 |

**The Civil Code file is different:** it is not OCR output. It is WIPO Lex's compiled text (amended to 1970), corrected from a scan of the 1948 Gazette (every article was read by Claude, not by a person), plus later changes the copy lacks: articles 377, 502 and 874 have an Arabic note inside the text, and 747–771 are marked repealed. The loader skips 78 of the 81 repeal notices (flag `not_searchable`). Its `status` is `compiled_to_1970_plus_later_amendments`, not `as_published`, and its `page_start` is empty. Details and limits: [`docs/more-laws.md`](../../../docs/more-laws.md#civil-code-scrum-510-part-2).

## Status: draft, not loaded into the chat

- **Nothing reads these files yet.** The chat still uses `backend/data/labor_law.jsonl` (Law 12/2003). Loading Law 14/2025 is SCRUM-582.
- **The labour file was checked in full** (11 Dec 2026): every word and number was compared with the text inside the Gazette PDF, and each difference was checked on the page image. About 547 OCR mistakes were fixed, in 207 of the 311 records.
- **The other two files were checked only by sample,** because their PDFs have no usable text to compare with. They probably still have OCR mistakes.
- **Not checked by a lawyer.** Check any quote against the Gazette page.
- **Sources and usage terms:** see [`docs/law-sources.md`](../../../docs/law-sources.md).
- Later amendments are not included, except in the Civil Code (five changes; the list may be incomplete).

## Fields

- `id`: unique, for example `labor-14-2025-…`.
- `part`: `promulgation` (issuing articles, مواد الإصدار) or `code` (the law itself). Article numbers repeat between the two, so always use `part` with `article_id`.
- `article_id`, `text`, `page_start`: the article number, its text and the Gazette page image it starts on. In the Civil Code file `page_start` is always `null`, because its text comes from the WIPO copy, not from page images. For a corrected article, the flag gives the page of the 1948 scan.
- `flags`: in the first three files, a flag means the record needs a human check. In the Civil Code file most flags say what was already done to the record:

  | Flag | Meaning |
  |---|---|
  | `fixed_from_gazette_pNN` | Corrected from page NN of the 1948 Gazette scan. No check pending |
  | `gazette_misprint_corrected_pNN` | The Gazette itself has a misprint on page NN, and the file has the corrected word. Our reading, so worth a check |
  | `amendment_not_in_copy:replace`, `:limit`, `:repealed` | A later change was added: new wording, a court ruling that limits a rule, or a repealed paragraph. Not checked on its Gazette issue, so it needs a check |
  | `repealed` | The article is repealed, and the text is only a notice saying so |
  | `not_searchable` | An instruction to `scripts/load_corpus.py`: don't load this record |

- `law_date`, `gazette_date`: the date of the law and the date it was published.
- `status`: `as_published`, except the Civil Code (see above).

`scripts/load_corpus.py` expects other field names (`source_name`, `article_number`, `heading`), so these files need a conversion before loading (SCRUM-582).
