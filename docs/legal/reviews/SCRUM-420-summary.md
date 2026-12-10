> مراجعة أولية بالذكاء الاصطناعي — ليست استشارة قانونية ولم يتحقق منها محامٍ. / AI pre-review — not legal advice, not checked by a lawyer.

# SCRUM-420 — pre-review summary (labour part only)

- **Brief:** `docs/legal/briefs/SCRUM-420-labor.md`
- **Report:** `docs/legal/reviews/SCRUM-420-labor.md` (full findings tables, Arabic wording, sources)
- **Input:** `docs/legal/inputs/SCRUM-420-kit.md` (copy of the interview kit from branch `docs/scrum-420-interview-kit`)
- **Status:** the report was rewritten once. The first version got the starting point of the Law 14/2025 art. 167 resignation-withdrawal window wrong, and cited the art. 1 exclusions as an "issuing" article. A spot-check against Wikisource caught both, and the second report fixes them.
- **Not lawyer-checked.** Every answer is a guess for a real labour lawyer to confirm. All Law 14/2025 text comes from Wikisource, not the Official Gazette.

## Source check against the Gazette text (2026-12-10)

The Gazette text was then found. The PDF reproduces Official Gazette issue 18 (تابع) of 3 May 2025 and comes from manshurat.org, which is a private legal site. Its extracted text is saved as `docs/legal/inputs/law-14-2025.txt`.

- **Match the Gazette wording:** issuing art. 1 (the exclusions), and arts. 146, 149, 150, 156, 165 and 167.
- **The exclusions are in issuing art. 1** (المادة الأولى من مواد الإصدار). The first report's citation was right after all; the "body art. 1" fix was wrong. Question 17's art. 1 part is answered.
- **Law 14/2025 has no limitation period and no deadline whose expiry loses a right.** All 298 articles plus the issuing articles were searched for تقادم / تسقط / يسقط / سقوط / لا تسمع. The only time limits are:
  - 3 days to challenge a suspension (art. 146);
  - 10 days to ask for a friendly settlement (art. 149), «مع عدم الإخلال بحق التقاضي»;
  - 10 days for the employer to decide on a resignation, and 10 days from the acceptance notice for the worker to withdraw it (art. 167).
  Any limitation period would have to come from another law. Questions 6 and 7 stay open for that.
- **Code:** the labour question wording now lives in `services/intake/fields.py` (`LABOR_TEMPLATE_QUESTIONS`), under SCRUM-614. It is a draft that the lawyer interview must confirm.

## Main findings

1. **Fields.** The 10 fields mostly fit labour cases, but three generic questions miss what a labour lawyer asks first:
   - `parties`: the employer's name and type (private company, government, or a household);
   - `key_dates`: the start date **and** the last working day;
   - `documents`: the contract, the insurance print-out, pay slips, and any signed resignation.
   The report gives new Arabic wording for each.
2. **New labour follow-ups**, asked only when the niche is `labor`: job status (still working, suspended, dismissed or resigned), job title and wage, written contract and its type, social insurance, and signed papers. Supporting them needs a code change, because today there is one fixed question per field. That decision belongs in SCRUM-422.
3. **Possibly missing fields.**
   - Plaintiff or defendant: fold into `parties` («انت العامل ولا صاحب الشغل؟»).
   - Case already filed, and earlier rulings: merge into one optional question.
   - Disputed amount: don't ask; the lawyer can estimate it from the wage and years of service.
   - Someone detained: not needed for labour.
4. **Urgency.** Three levels are enough. The labour "urgent" examples should be:
   - a suspension from work in the last ~3 days (art. 146);
   - a dismissal in the last ~10 days (art. 149);
   - a resignation whose acceptance was notified in the last ~10 days (art. 167);
   - a hearing this week.
   **No source was found for any deadline that loses a right, or for a limitation period (تقادم), under 14/2025.**
5. **Niche.** Keep one `labor` niche. Under art. 1, state employees and domestic workers are outside the law, so state employees probably belong in `administrative`. Domestic workers and social insurance disputes are open questions.
6. **Stories.** CS-01 is clearly labour. CS-12 is probably labour when the housing came with the job and there is no separate lease, and real estate when there is a separate lease. The report proposes 5 new labour test stories (LT-01 to LT-05) for the intake test set after a lawyer agrees.
7. **Other niches still needing a real lawyer:** personal status, criminal, civil, commercial, real estate (including the other side of CS-12), administrative (confirm that state employees belong there), economic, tax and customs, intellectual property.

## Questions for the real labour lawyer (17, about 10–15 minutes)

1. To decide whether to accept a labour case, mark each field Required (R), Optional (O) or Not needed (N): facts / parties / key dates / urgency / city / budget / documents / deadlines / preferred times.
2. For `parties`, should we also ask for (a) the employer's name and (b) private company, government or public sector, or household? Yes / no for each.
3. For `key_dates`, is it right to ask for **both** the start date and the last working day? Yes / no. Anything else?
4. Should we add these labour questions? Yes / no for each: job status, job title and wage, written contract and its type, social insurance, signed papers. Which **one** matters most?
5. Disputed amount: (a) ask for it, or (b) leave it out and estimate it from the wage and years of service? Pick one.
6. Under Law 14/2025, does missing the 10-day window in art. 149 lose any right, given that it starts «مع عدم الإخلال بحق التقاضى»? Is there any other deadline after dismissal that loses a right? Which article?
7. Is there a limitation period (تقادم) for labour claims that we should treat as urgent? Which law and article?
8. Art. 167: (a) is withdrawal within 10 days of the employer's notice of acceptance your reading? (b) If a resignation is deemed accepted with no decision, when does the window start? (c) Is a blank resignation signed at hiring and never approved by the administrative authority valid? Yes / no / depends.
9. Do you agree with the urgent examples: suspension in the last ~3 days, dismissal in the last ~10 days, resignation acceptance notified in the last ~10 days, a hearing this week? Yes / change.
10. City: does the place of **work** or the worker's **home** decide which labour court? Should we ask for both?
11. Budget: do you often agree on a share of the award instead of a fixed fee? Should budget stay required for labour?
12. Niche label «عمل وعمال»: keep / rename to «عمل وعمال (مشاكل الشغل مع صاحب العمل أو العامل)» / other.
13. Routing: state employee → administrative or labour? Domestic worker → labour or civil? Social insurance or pension dispute → labour, administrative, or a new niche? Does «وفيما عدا ما ورد بشأنه نص خاص» in art. 1 change any of these?
14. CS-01: labour? After the facts, what is the first question you would ask?
15. CS-12: labour or real estate? Does a separate lease with rent change the answer? Why?
16. Can test stories LT-01 to LT-05 be used with the niches listed in the report? Mark any you disagree with.
17. Are these Law 14/2025 citations right: art. 1 (exclusions), and arts. 146, 149, 150, 156, 157, 164, 165, 167, 176, 177, 271? Is art. 1 the first article of the issuing provisions or of the law body?

## Next

- Run the labour interview with these questions and record the answers in `docs/SCRUM-420-interview-results.xlsx`.
- Record the decisions in **SCRUM-422**.
- Other niches: a separate interview, or more goldfish runs later.
