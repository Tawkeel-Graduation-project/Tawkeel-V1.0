# Citation correctness report

Date: 2026-12-01
Status: **done as a baseline.** Rubric, sample review and rates are complete. Limits are listed below. Not a proof of grounding.
Reviewer: Claude (AI assistant). Blind sample of 20 claims checked by Esraa (see Teammate check).
Rubric: [eval/citation_rubric.md](citation_rubric.md)
Claim sheet: [eval/citation_review.csv](citation_review.csv)
Answers: [eval/answers.jsonl](answers.jsonl)

## Setup

- Questions: the 20 in [eval/questions.csv](questions.csv).
- Retrieval: BM25 top 5 articles per question ([search.py](../search.py)).
- Generation: `gemini-3.1-flash-lite` with temperature 0, answer returned as claims, each with a cited article id ([generate.py](../generate.py)).
- Claims: 66 in total. Each was checked against the text of the article it cites.

## Results

| Label | Count | Rate |
|---|---|---|
| S: Supported | 60 | 90.9% |
| P: Partly supported | 3 | 4.5% |
| U / W / N: Unsupported | 3 | 4.5% |

- **Supported rate:** 60 / 66 = 90.9%
- **Unsupported rate:** (U + W + N) / 66 = 3 / 66 = 4.5%
- **95% upper bound on the unsupported rate:** about 12% (three errors in 66 claims, Poisson bound). Claims come in clusters inside answers, so the bound on answers is wider.

Answers: 20 reviewed. 19 returned claims. Q02 returned no claims, because retrieval did not include its gold article (`consumer-181-2018-code-64`, a known miss in [eval/results.txt](results.txt)).

## What went wrong

- **Q03, claim 3 (U):** the answer says the supplier grants the Friend-of-the-Consumer certificate. Article 60 says the Authority (الجهاز) grants it.
- **Q06, claim 2 (P):** the 30-day window is the consumer's right under article 21. The answer presents it as a limit on the supplier's duty.
- **Q05, claim 1 (U):** article 10 reads "وثمن المنتج" (the product's price), not "اسم المنتج" (its name). The corpus has "وشم" (OCR error). This was confirmed on the page image, `consumer_p008.png`.
- **Q11, claim 7 (U):** article 18 item 2 (checked on the page image, `personal_p017.png`) bars the sender from disclosing contact data to the data subject. The claim reverses this to disclosing the data subject's own data. The corpus text is correct. Changed from P after the image check.
- **Q20, claim 1 (P):** the article says the fund is spent on the facility's activities ("عمل المنشأة"). The claim says "عمال المنشأة" (workers).
- **Q13, claim 2 (P):** the aggravated penalty in article 36 covers collecting, processing, disclosing or making data available without consent. The claim names only processing. (Changed from S after the teammate check.)

## Teammate check

Esraa checked a blind sample of 20 claims (all 4 non-S claims plus 16 random S claims) in [eval/teammate_check.csv](teammate_check.csv).

- **Agreement before my re-check:** 15 of 20 (75%).
- **Changed after re-check:** Q13 claim 2, from S to P, because the claim narrows the article 36 acts to processing only.
- **Kept, with a reason:**
  - Q03 claim 3 (U): the reviewer read the "grants the certificate" clause as the supplier's. Article 60 gives it to the Authority.
  - Q06 claim 2 (P): the 30 days is the consumer's window, not a deadline for the supplier.
  - Q11 claim 7: Esraa labelled S. I changed mine from P to U after checking the page image. The image confirms the article says "للشخص المعني بالبيانات", so the claim reverses the rule.
  - Q20 claim 1 (P): "عمل المنشأة" versus "عمال المنشأة". The reviewer read this as S.
- **Agreement after re-check:** 16 of 20 (80%). The 4 remaining disagreements are Q03 (clear from article 60), Q06 and Q20 (judgement on the wording), and Q11 (the image confirms the article, and the claim reverses it).
- **Notes lost:** Excel saved the reviewer's notes with "?" in place of Arabic. The labels are intact. The notes need to be saved again as "CSV UTF-8" if they matter.

## Limitations

- **Reviewer:** the main review was done by an AI assistant. The teammate check covered 20 of 66 claims (see above). No lawyer has reviewed the labels.
- **Sample size:** 20 questions, all written by the team. Real user questions may behave differently.
- **Corpus OCR:** article 10 (Q05) has an OCR error in the corpus ("وشم" for "وثمن"), confirmed on the page image. The image was read by Claude at reduced resolution, so a person should confirm "وثمن" at full size. The other 65 claims were checked against the corpus text only.
- **Missed answers:** Q02 had no answer at all. This is a retrieval miss, not a citation error, and it is not counted in the rates.
- **Question coverage:** some answers gave a true claim that is not the most direct answer. For example, Q10 asks about sensitive data, and the answer cites article 2 and the licence rules, but not article 12, which covers sensitive data.
