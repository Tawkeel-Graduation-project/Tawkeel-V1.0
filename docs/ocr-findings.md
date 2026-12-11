# OCR findings (SCRUM-450)

## What it does

OCR turns page images of Arabic legal documents into text. So far it was used once, offline, to read three laws from the Official Gazette (175 pages). The results are in [`backend/data/laws/`](../backend/data/laws/README.md). It is not part of the running app.

**Decision:** use **Chandra OCR 2** for printed Arabic legal text, with the safety checks below. Keep **Qwen2.5-VL-3B** as the fallback for handwriting.

## How it was tested

### 1. Engine benchmark (Sprint 0)

Nine images: 3 handwritten, 3 printed Arabic, 3 forms with tables. Full method and raw outputs: [legal_ocr_comparison](https://github.com/Tawkeel-Graduation-project/legal_ocr_comparison).

CER is the character error rate and WER the word error rate; lower is better. Both are from the clean run, where repeated loops are collapsed.

| Engine | CER | WER | Legal terms found | Median CER |
|---|---|---|---|---|
| Qwen2.5-VL-3B | 0.44 | 0.62 | 70% | 0.47 |
| Chandra OCR 2 | 1.02 (0.29 without `tabled_data_02`) | 1.36 | 83% | 0.31 |
| Tesseract | 0.62 | 0.89 | 20% | 0.76 |
| Qari-OCR | 1.71 | 2.18 | 48% | 2.20 |

CER by document type:

| Type | Chandra | Qwen | Tesseract | Qari |
|---|---|---|---|---|
| Printed Arabic | **0.11** | 0.27 | 0.39 | 1.84 |
| Handwritten | 0.50 | **0.42** | 0.75 | 0.44 |
| Forms with tables | 2.34 | **0.64** | 0.79 | 2.33 |

Chandra's overall score is worse because of one image, `tabled_data_02`, where it repeated text for about 8,300 characters. It was chosen because the laws are printed text, where it is the most accurate.

### 2. Check on the real Gazette pages

- **Length:** no page was longer than 2.5 times the median (1,404 characters), so there was no sign of runaway text.
- **Reading by hand:** 131 of the 448 records were compared with the page images: 81 were correct, 22 had cosmetic errors and 28 had errors that matter. The 28 were fixed, each one checked on its page image.
- **Full comparison for Law 14/2025:** the Gazette PDF of this law has its own text, so every word and number was compared with it. Each difference was then checked on the page image. This found about 547 OCR mistakes in 207 of the 311 records, out of about 20,000 words. All are fixed. Some changed the meaning: a minimum fine of «ألف» instead of «ألفى» (articles 283 and 287), «ويحظر» instead of «ويجوز» (article 141), and article numbers missing from two lists (articles 288 and 296).

## Known limits

- **OCR can swap one real word for another,** and the sentence still looks normal. Automatic checks miss many of these, so legal text needs a check against the page.
- **The other two laws were only checked by sample.** Their PDFs have no usable text to compare with: 69 of their 137 records were read by hand, and the rest probably still have mistakes.
- **If a PDF has usable text, read that text instead of using OCR.** It would have avoided most of these mistakes.
- **The benchmark is small:** nine images, three per type.
- **Error rate on the Gazette pages is measured only for Law 14/2025,** because the other two laws have no correct text to compare with.
- **Handwriting is weak:** even the best engine had a CER of 0.42. Nothing was tested on handwritten legal documents.
- **Tables are scored unfairly:** Chandra keeps table structure, which the scores ignore.

## Needed before OCR runs in the app

1. Limit the length of the output for each page (for example 1,500 tokens).
2. Stop when a line or phrase repeats three times or more.
3. Flag pages with output longer than 2.5 times what is expected.
