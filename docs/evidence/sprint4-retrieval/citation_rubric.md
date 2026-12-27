# Citation correctness rubric

Purpose: check whether the passage an answer cites actually supports the claim it is cited for.
Scope: manual review. No automatic scoring.

## Unit of review

- **Claim:** one factual sentence or clause in an answer that states a legal rule, a number, a duration, a fine, a right, or a duty.
- **Citation:** the article id the answer attaches to that claim (for example `labor-14-2025-code-131`).
- Sentences that only restate the question, or give general advice without a legal claim, are not claims.

## Labels

Pick exactly one label per claim.

| Label | Meaning |
|---|---|
| **S: Supported** | The cited article states the claim. Every number, amount, duration and condition in the claim matches the article. |
| **P: Partly supported** | The cited article supports part of the claim. Another part is missing from the article, or is added to it. |
| **U: Unsupported** | The cited article does not state the claim, or states something different. |
| **W: Wrong article** | The claim is supported by a different article in the corpus, but the answer cites the wrong one. Name the right article in the notes. |
| **N: No citation** | The claim has no citation. |

## Checks for each claim

1. Read the cited article in `corpus\all.jsonl` (search by id).
2. Compare the claim with the article text, word by word for numbers, amounts and durations.
3. If a number or term in the article looks wrong, check the page image (`ocr\dataset\gazette\<law>\<law>_pNNN.png`). If the image is different from the corpus text, mark the claim as supported or unsupported on the image, and add the note `corpus OCR error`.
4. Record the label, the article id, and a one-line note.

## Notes that matter

- Corpus OCR errors are counted separately, so they don't count against the answer.
- A claim that is true in general but not in the cited article is U, not S.
- A claim with the right article but a wrong number is P or U (the note says which).

## Rates to report

- **Supported rate** = S / all claims.
- **Unsupported rate** = (U + W + N) / all claims.
- **Partly supported** = P / all claims, reported on its own.
- Report the number of answers and claims reviewed, the reviewer, and the date.

## Sample

- Use answers to the 20 questions in `eval/questions.csv` (one answer per question), or another set agreed with the team.
- Review every claim in each answer. Don't review only the first claim.
- A sample of 20 answers gives a 95% upper bound of about 14% for zero errors (1 − 0.05^(1/20) ≈ 0.139). Report that bound with the rates.

## Record

Keep one row per claim in `eval/citation_review.csv` with the columns: `answer_id, claim_no, claim, cited_id, label, correct_id_if_W, note`.
