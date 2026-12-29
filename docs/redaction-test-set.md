# Redaction test set (SCRUM-535)

`backend/data/eval/redaction_test_set.jsonl` holds 60 invented texts with every identifier marked. It is the input for measuring the redaction detector: how many identifiers it misses (SCRUM-536), and whether hiding them makes answers worse (SCRUM-537). `backend/tests/test_redaction_test_set.py` checks that the file is well formed.

## What is in it

| | Count |
|---|---|
| Texts | 60: 29 chat questions, 18 intake messages, 13 case notes |
| Texts with identifiers | 40 |
| Texts with none (traps) | 20 |
| Formal / colloquial / mixed with English | 26 / 30 / 4 |

| Identifier type | Marked | Detected today? |
|---|---|---|
| `person` | 24 | yes |
| `phone` | 11 | yes (mobile and landline) |
| `address` | 8 | yes |
| `email` | 6 | yes |
| `national_id` | 5 | yes |
| `case_number` | 5 | **no** (pending merge in PR #598) |
| `iban` | 4 | **no** (pending merge in PR #598) |
| `car_plate` | 4 | yes |

The first six types are the ones `services/llm/redaction/labels.py` knows (`car_plate` added for SCRUM-481). `case_number` and `iban` are in PR #598 (`SCRUM-529`).

**The traps** look like identifiers but aren't. Examples: a law number («القانون رقم 14 لسنة 2025») next to case numbers that look the same, a 14-digit invoice number, «السيد الوزير المختص» (a title word followed by a job), and «شارع» used without an address. They show whether the detector hides text it should leave alone.

## Line format

```json
{"id": "RT-003", "kind": "intake_message", "register": "colloquial",
 "text": "اسمي كريم عادل فوزي، ورقمي القومي 29005120101234، ...",
 "spans": [{"type": "person", "start": 5, "end": 19, "text": "كريم عادل فوزي"}, ...],
 "note": "three types in one message"}
```

`start` and `end` are character positions in `text` (Python string indexes), so `text[start:end] == span text`.

## How identifiers are marked

- **person:** the name as written, without title or role words (السيد، الأستاذ، الحاج، المدعي، الشاهد). A first name alone counts. A company name does not.
- **phone:** the whole number with its spaces, dashes and country code (+20, 0020). Landlines count too.
- **national_id:** all 14 digits, in Arabic-Indic or Western digits.
- **email:** the whole address.
- **address:** from the building number or street word to the end of the place (district, city, or a landmark such as «جنب مسجد النور»). A city name alone is not marked.
- **case_number:** the number and year of a lawsuit or police report («٢٣٤٥ لسنة ٢٠٢٥»), not the court name after it. Law numbers are never marked.
- **iban:** the whole IBAN.
- **car_plate:** the letters and digits of the plate.

Places and organisations are not marked: whether they count as personal data is a product decision that hasn't been made.

## The data is invented

Names, numbers and addresses were made up. Emails use only the reserved test domains `example.com`, `example.org` and `example.net`, and the test checks this. National IDs and IBANs have a valid format but were not taken from real people. Any match with a real number would be a coincidence.

## Limits

- One annotator, with no second check yet.
- 60 texts are enough to compare types and versions, not to give exact rates.
- The texts are short. Real intake chats are longer and spread details over several turns.

## Results: today's rule-based detector (SCRUM-536)

`backend/scripts/eval_redaction.py` runs a detector over the set and writes `backend/data/eval/results/redaction_rules.json`. An identifier counts as **caught** when a detected span overlaps it, and as **fully hidden** when every letter and digit of it is inside detected spans. Only fully hidden keeps it from the model.

```bash
cd backend
uv run python scripts/eval_redaction.py
```

Results for `RuleBasedDetector` (SCRUM-481 + SCRUM-483 + #563 sentence-final emails):

| Type | Marked | Caught | Fully hidden | Previous (12 Dec 2026) |
|---|---|---|---|---|
| `national_id` | 5 | 5 | 5 | 5 |
| `phone` | 11 | 11 | 11 | 10 |
| `email` | 6 | 6 | 6 | 5 |
| `person` | 24 | 24 | 24 | 7 |
| `address` | 8 | 8 | 8 | **0** |
| `case_number` | 5 | 0 | 0 | 0 |
| `iban` | 4 | 0 | 0 | 0 |
| `car_plate` | 4 | 4 | 4 | 0 |

- **Leak rate:** **9 of the 40 texts** with identifiers still show at least one identifier to the model (`0.225`, down from 31 of 40; overall `recall_fully_hidden`: `0.866`, 58/67): 5 case numbers and 4 IBANs (pending PR #598). Combined results should be re-run once PR #598 merges.
- **Over-redaction:** **0 of the 20 texts** without identifiers (down from 3 of 20), 0 false-positive spans, 0 type mix-ups, and 0 hits across all 736 corpus/question rows (`labor_law.jsonl`, `laws/labor-14-2025.jsonl`, `laws/consumer-181-2018.jsonl`, `laws/personal-data-151-2020.jsonl`, `questions.jsonl`). Note: these scores reflect the 60 short synthetic texts rather than unrestricted real-world chats.

What remains outside this PR:

- **Email (6 of 6):** all marked emails (including sentence-final addresses ending with «.», such as `RT-002`) are caught and fully hidden (merged from PR #563).
- **Case numbers and IBANs:** fixed in pending PR #598 (`SCRUM-529`).
- **Bare `العامل`/`الموظف` + name** without a case-narrative cue (`أصيب`/`حضر`/`اسم`, etc.) is intentionally skipped so statutory Labour Law text is not over-redacted; unintroduced names outside the rule triggers still warrant evaluation against longer real chats (and optional NER in SCRUM-530).

With 60 texts, these are counts to compare versions, not exact rates. Re-run after any change to the detector.

## Adding an NER model for names (SCRUM-530)

`backend/scripts/benchmark_ner.py` adds an Arabic NER model's names to the rule-based detector and scores the result with the same metrics. Results are in `backend/data/eval/results/ner_benchmark.json`.

Two models were tried, both Apache 2.0 and 436 MB, run locally on a laptop CPU (Intel, 8 GB RAM) on 12 Dec 2026:

| Setup | Names fully hidden | Texts still leaking | Spans hidden that aren't identifiers | Time per text |
|---|---|---|---|---|
| Rules only | 7 / 24 | 31 / 40 | 3 | under 1 ms |
| **Rules + `CAMeL-Lab/bert-base-arabic-camelbert-msa-ner`, names** | **24 / 24** | **21 / 40** | **3** | about 80 ms |
| Rules + same model, names and places | 24 / 24 | 20 / 40 | 6 | about 90 ms |
| Rules + `CAMeL-Lab/bert-base-arabic-camelbert-mix-ner`, names | 23 / 24 | 22 / 40 | 4 | about 80 ms |

**Recommendation: `camelbert-msa-ner`, for names only.**

- It found every marked name, including colloquial ones with no title word («أنا محمود سعيد…», «معاك إسلام»), and it added no false alarms.
- The `mix` model missed the English name «Youssef Nabil» and tagged a stray letter.
- Adding places hides one more address but adds three false alarms: «الجيزة» in a court's name, and broken word pieces. The address gap is better fixed in the rules (see above).

Before it goes into the app (SCRUM-481):

- It needs `transformers` and `torch` (CPU), several hundred MB, plus the 436 MB model, which makes the Docker image much bigger. Whether to add them, and where the model is stored, is a decision for the backend and security owners.
- It uses about 1 GB of RAM while running.
- 60 short invented texts are not enough to promise this recall on real chats. Re-run on longer, real-looking intake chats first.
