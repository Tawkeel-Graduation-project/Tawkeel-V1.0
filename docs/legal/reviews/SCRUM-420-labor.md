> مراجعة أولية بالذكاء الاصطناعي — ليست استشارة قانونية ولم يتحقق منها محامٍ. / AI pre-review — not legal advice, not checked by a lawyer.

# SCRUM-420: labour pre-review of the intake interview kit (second version)

Brief: `docs/legal/briefs/SCRUM-420-labor.md`. Goldfish: lawyer-labor. Scope: the labour niche only. This file replaces the first report, which failed the spot-check.

## Summary

- For labour, the 10 fields are mostly right. Three generic questions (`parties`, `key_dates`, `documents`) miss what a labour lawyer usually asks first: **who the employer is (private company, government or a household)**, **when the job started and when it ended**, and **which work papers the client has** (contract, insurance print-out, pay slips, any signed resignation).
- I suggest 6 labour follow-up questions, asked only when the niche is `labor`: job status (still working, suspended, dismissed or resigned), job title and wage, written contract and its type, social insurance, a complaint already made, and any paper the client signed (rows L1 to L6).
- Urgency: three levels are enough. For labour, "urgent" should cover **a dismissal in the last ~10 days** (art. 149 sets a 10-day window to ask for a friendly settlement), **a suspension from work in the last 3 days** (art. 146), and **an employer's notice in the last 10 days that a resignation was accepted** (art. 167: the worker can withdraw within 10 days **of that notice**). This replaces the first report's wrong example "resignation signed in the last few days".
- Niche: keep one `labor` niche. State employees and domestic workers are outside the law (Law 14/2025, art. 1, «وفيما عدا ما ورد بشأنه نص خاص»). CS-01 is clearly labour. CS-12 is probably labour when the housing came with the job and there is no separate lease.
- Every pre-filled answer is a **guess** for the lawyer to confirm. All Law 14/2025 text comes from Wikisource, not the Official Gazette, so it is at most medium confidence.

### What changed from the first report

1. **Art. 167 (resignation) corrected** in the mapping table, F9, L6, U1, LT-02 and the lawyer questions. The withdrawal window runs from the employer's notice of acceptance, and the withdrawal must be written and approved by the administrative authority.
2. **The exclusion of state employees and domestic workers** is now cited as "Law 14/2025, art. 1", with its exception «وفيما عدا ما ورد بشأنه نص خاص». The first report called it "issuing art. 1".
3. **Arts. 149, 150 and 156 were re-read from Wikisource** and their key words are quoted below. Arts. 146 and 164 were added after reading them in full.

### Law sources used

- **Law 12/2003 (repealed):** `backend/data/labor_law.jsonl`. Used only to show what the old text said.
- **Law 14/2025 (in force):** Wikisource, «قانون العمل 14 لسنة 2025 - مصر»: https://ar.wikisource.org/wiki/قانون_العمل_14_لسنة_2025_-_مصر (written **WS** below). The page says it was published in الجريدة الرسمية، العدد ١٨ في ٣ مايو ٢٠٢٥. I did not open the Official Gazette. In this run I read every 14/2025 article below directly from WS. I did not use the blog the first report used.

| 14/2025 article (WS) | Key words, quoted from WS | Old 12/2003 article (`labor_law.jsonl`) |
|---|---|---|
| art. 1 (WS labels it «المادة الأولى») | «وفيما عدا ما ورد بشأنه نص خاص، لا تسري أحكام هذا القانون والقانون المرافق على: (١) العاملين بأجهزة الدولة ووحدات الإدارة المحلية والهيئات العامة، (٢) عمال الخدمة المنزلية ومن في حكمهم.» | art. 4. The old text also excluded (جـ) «أفراد أسرة صاحب العمل الذين يعولهم فعلا». WS shows no such third group in 14/2025. |
| 146 | A worker may contest a suspension from work by a petition to «قاضى الأمور الوقتية بالمحكمة العمالية المختصة، وذلك خلال ثلاثة أيام من تاريخ إخطاره أو علمه بصدور القرار المتظلم منه». The judge rules «فى اليوم التالى لتقديمه على الأكثر». Applies to suspensions under items 1 and 2 of art. 145, which I did not read. | not mapped |
| 149 | Either side may, «خلال عشرة أيام من تاريخ نشوء النزاع»، ask for a friendly settlement by a committee chaired by «مدير مديرية العمل، أو من ينيبه». It opens with «مع عدم الإخلال بحق التقاضى». The committee must finish «خلال واحد وعشرين يومًا من تاريخ تقديم الطلب». A settlement becomes enforceable through the urgent-matters judge. | art. 70. The old text had a 45-day court deadline «وإلا سقط حقه في عرض الأمر على المحكمة». |
| 150 | If settlement fails, the case goes to the labour court «بناء على طلب أى من طرفيه». A hearing is set «فى مدة لا تجاوز عشرين يومًا من تاريخ ورود الطلب». In dismissal cases the court decides «بصفة مستعجلة خلال ثلاثة أشهر من تاريخ أول جلسة» and may order the employer to pay «ما يعادل أجره من تاريخ الفصل، وبحد أقصى ستة أشهر». Reinstatement is ordered if the dismissal was for union activity and the worker asks for it. | art. 71 |
| 156 | «إذا كان عقد العمل غير محدد المدة، جاز لأى من طرفيه إنهاؤه بشرط أن يخطر الطرف الآخر كتابة قبل الإنهاء بثلاثة أشهر.» The article starts «مع عدم الإخلال بأحكام المادة (١٦٥)». The 3 months does not depend on length of service. | arts. 110 and 111 (old: depended on length of service) |
| 157 | «لا يجوز لأصحاب الأعمال والعمال إنهاء عقد العمل غير محدد المدة، إلا بمبرر مشروع وكاف.» | art. 110 |
| 164 | If the employer ends an open-ended contract «دون إخطار أو قبل انقضاء مهلة الإخطار»، it must pay «مبلغًا يعادل أجره عن مدة المهلة، أو الجزء الباقى منها». If the worker ends it, the contract ends «من وقت تركه العمل». | not mapped |
| 165 | For termination «لسبب غير مشروع»، compensation is at least two months' wage for each year of service (WS paraphrase; I did not quote the full text). | art. 122 |
| 167 | Resignation must be written, signed by the worker or a special agent, «ومعتمدة من الجهة الإدارية المختصة». «ولا تنتهى خدمة العامل إلا بالقرار الصادر بقبول الاستقالة». The worker keeps working until the employer decides «خلال عشرة أيام من تاريخ تقديمها، وإلا اعتبرت مقبولة بفوات هذه المدة». The worker may withdraw «خلال عشرة أيام من تاريخ إخطار صاحب العمل بقبول الاستقالة على أن يكون هذا العدول مكتوبًا ومعتمدًا من الجهة الإدارية المختصة»، and then «تعتبر الاستقالة كأن لم تكن». | art. 119 (old: written resignation; withdraw in writing «خلال أسبوع من تاريخ إخطار صاحب العمل للعامل بقبول الاستقالة») |
| 176, 177 | «تنشأ بدائرة اختصاص كل محكمة ابتدائية محكمة تسمى "المحكمة العمالية"» (176). The labour court has jurisdiction «دون غيرها» (177). I did not read the full list in 177. | art. 71 |
| 271 | An employer «فى المناطق البعيدة عن العمران» must provide food and «المساكن الملائمة مع مراعاة تخصيص بعضها للعمال المتزوجين». The minister sets the housing specifications. | not mapped |

I found **no** 14/2025 article on a deadline to sue after the settlement stage, and **no** article on a limitation period (تقادم), in arts. 146 to 177 or at the end of the page (up to art. 298). The only lapse wording seen elsewhere was art. 125 on unused leave, which is not relevant to intake.

## Findings

Some suggestions add a labour follow-up question. Today the code has one fixed question per field and no niche-specific questions (`services/intake/fields.py`, `TEMPLATE_QUESTIONS`), so these would need a code change. That is a team decision for SCRUM-422.

### A. The 10 intake fields

| # | item | problem or OK (pre-filled lawyer guess) | suggested change | source | confidence | needs lawyer? |
|---|---|---|---|---|---|---|
| F1 | `facts` «احكيلي باختصار إيه اللي حصل؟» | **Required.** Clear. OK as an opening question. | Keep. | `fields.py` | high | no |
| F2 | `niche` (not asked) | **Required.** Working it out from the story is fine for labour, because words like رفدني / مشّوني / مستحقاتي / صاحب الشغل are strong signals. The risk is state employees, who are outside the law. | Keep, and add a rule: if the employer is a ministry, government body, local unit or public authority, suggest `administrative` or `unsure`. See N1. | Law 14/2025, art. 1 (WS), «وفيما عدا ما ورد بشأنه نص خاص»; old art. 4 | medium | yes |
| F3 | `parties` «مين الطرف التاني…» | **Required.** Clear, but too general for labour. Before accepting, a labour lawyer needs (a) the employer's name, to check for a conflict of interest, (b) the type of employer: private company, public sector, government, or a household, which decides whether this law applies at all, and (c) whether the client is the worker or the employer. | **Change.** Labour follow-up: «اسم الشركة أو المكان اللي كنت شغال فيه إيه؟ وهي شركة خاصة، ولا حكومة أو قطاع عام، ولا شغل في بيت؟» | Law 14/2025, art. 1 (WS) | medium | yes |
| F4 | `key_dates` «إمتى حصل ده تقريباً؟» | **Required.** «ده» points to one event. Labour cases need at least two dates: **when the job started** (compensation is counted per year of service) and **the last working day or dismissal date** (the 10-day settlement window runs «من تاريخ نشوء النزاع»). | **Change.** Labour wording: «اشتغلت هناك من إمتى؟ وآخر يوم شغل ليك كان إمتى تقريباً؟ مش لازم تاريخ بالظبط.» | 14/2025 arts. 149, 165 (WS); old arts. 70, 122 | medium | yes |
| F5 | `urgency` | **Required.** The wording is clear. The examples (hearing, arrest, eviction) don't fit labour well. | Keep the question. Change the examples (see U1). | `fields.py` `URGENCY_LABELS` | medium | yes |
| F6 | `city` «المشكلة دي في أنهي مدينة أو محافظة؟» | **Required.** There is a labour court in the area of each court of first instance. My guess is that the place of work matters more than the client's home, but I found no source on how venue is chosen. | **Small change:** «الشغل كان في أنهي مدينة أو محافظة؟ وانت ساكن فين؟» | 14/2025 art. 176 (WS). Venue rule: لا يوجد مصدر / no source found | low | yes |
| F7 | `budget` | **Guess: keep, but don't block on it.** Dismissed workers often have little cash. Some lawyers may take a share of the award. I found no source on fee rules. | Keep the question. Accept answers like «نسبة من اللي هاخده» or «مش عارف» as valid, and never turn them into a number. | لا يوجد مصدر / no source found | low | yes |
| F8 | `documents` (optional) | **Guess: optional, but very useful.** The examples «عقد، إيصالات، محضر» miss the key labour papers. | **Change** the wording for labour: «معاك أي ورق من الشغل؟ زي العقد، برنت التأمينات، قسايم المرتب أو تحويلات البنك، جواب فصل أو إنذار، أو أي ورقة مضيت عليها؟ ولو مفيش قول «مفيش».» | `fields.py`; proof of a job without a written contract: old art. 32 only. I did not re-read a 14/2025 article on this in this run. | medium | yes |
| F9 | `deadlines` (optional) | **Guess: optional, but it should catch labour deadlines.** An ordinary worker won't know that these are time-sensitive: a recent dismissal (art. 149, 10 days from when the dispute arises), a suspension (art. 146, 3 days from notice), or a recent **notice that a resignation was accepted** (art. 167, withdrawal within 10 days of that notice, in writing and approved by the administrative authority). A resignation that was only handed in is not yet a running withdrawal deadline: the employer has 10 days to decide, and then it is deemed accepted. | **Change:** «في جلسة في المحكمة أو شكوى في مكتب العمل مستنية رد؟ أو صاحب الشغل وقفك عن الشغل أو فصلك من أيام قليلة؟ أو قدمت استقالة، أو بلّغوك إنهم قبلوها، من أقل من أسبوعين؟ ولو مفيش قول «مفيش».» | 14/2025 arts. 146, 149, 167 (WS) | medium | yes |
| F10 | `preferred_times` | **Not needed to accept.** Optional. Fine. | Keep. | `fields.py` | high | no |

### B. The kit's possibly missing fields

| # | item | problem or OK (pre-filled lawyer guess) | suggested change | source | confidence | needs lawyer? |
|---|---|---|---|---|---|---|
| M1 | Plaintiff or defendant | **Matters.** In labour, the useful question is "worker or employer", not court roles. Employers ask too, for example when a worker leaves without notice: the 3-month notice binds «أى من طرفيه». | Fold it into `parties`: «انت العامل ولا صاحب الشغل؟» Don't add a separate field. | 14/2025 art. 156 (WS) | medium | yes |
| M2 | A case already filed (number, court) | **Matters a lot.** The lawyer needs the stage: settlement committee (21 days), labour court (hearing within 20 days), or appeal. | Add as optional: «في شكوى في مكتب العمل أو قضية مرفوعة فعلاً؟ لو آه، إمتى وفين؟ ورقمها لو معاك.» | 14/2025 arts. 149, 150 (WS) | medium | yes |
| M3 | Another lawyer already on it | **Optional.** It matters for professional courtesy, not for labour law itself. | Ask once, optional: «في محامي تاني ماسك الموضوع دلوقتي؟» | لا يوجد مصدر / no source found | low | yes |
| M4 | Disputed amount | **Guess: don't ask for the amount.** Workers rarely know what they are owed. The lawyer can estimate it from the **wage** and **years of service**: at least 2 months' wage per year (art. 165), notice pay for the 3 months or what is left of them (arts. 156, 164), and an interim payment of up to 6 months' wage (art. 150). | Replace with L2 (wage) plus the start date in F4. If the client states an amount, record it as the client's claim, exactly as said. | 14/2025 arts. 150, 156, 164, 165 (WS) | medium | yes |
| M5 | Someone detained | **Not needed for labour.** The rare overlap (for example, an employer files a theft report against the worker) will show up in `facts`, and the niche may then become criminal (see LT-05). | Don't ask it in labour cases. | none needed (intake design point) | high | no |
| M6 | Earlier rulings | **Rare in labour.** It overlaps with M2. | Merge into the M2 question: «…أو صدر فيها حكم؟» | لا يوجد مصدر / no source found | medium | yes |

### C. Labour-specific fields I suggest adding

All of these are asked only when niche = `labor`. All are optional, and each is asked once.

| # | item | problem or OK (pre-filled lawyer guess) | suggested change | source | confidence | needs lawyer? |
|---|---|---|---|---|---|---|
| L1 | Job status: still working, suspended, dismissed or resigned | **Matters most.** It decides the path: dismissal leads to compensation and the urgent court track, resignation has its own rules, a suspension has a 3-day challenge window, and a current employee may only have unpaid wages. | «انت لسه شغال هناك، ولا موقوف عن الشغل، ولا اتفصلت، ولا قدمت استقالة؟» | 14/2025 arts. 146, 150, 157, 165, 167 (WS) | high | yes |
| L2 | Job title and monthly wage | **Matters.** The wage is the base for notice pay, compensation and the interim payment. | «كنت شغال إيه، وكان مرتبك الشهري كام تقريباً؟ ولو مش عايز تقول، عادي.» Store only the client's words and never compute anything. | 14/2025 arts. 150, 164, 165 (WS); old art. 1(ج) on what counts as wage (cash or in kind) | high | yes |
| L3 | Written contract and its type (fixed term or open-ended) | **Matters.** The 3-month notice, notice pay and the "lawful and sufficient reason" rule are written for open-ended contracts. Whether a contract with no written term counts as open-ended under 14/2025 I did not re-read in this run (the first report cited art. 88). | «كان في عقد مكتوب مضيت عليه؟ ولو في، كان لمدة محددة (سنة مثلاً) ولا مفتوح؟ لو مش عارف قول «مش عارف».» | 14/2025 arts. 156, 157, 164, 165 (WS). Art. 88: not re-checked. | medium | yes |
| L4 | Complaint already made to the labour office or settlement committee | **Matters.** It shows the stage and whether the 10-day request window was used. | Covered by the M2 question. | 14/2025 art. 149 (WS) | medium | yes |
| L5 | Social insurance status | **Likely matters.** It is common proof that the job existed and may be a separate claim. I found no 14/2025 article for this. | «كنت متأمن عليك في التأمينات؟ لو مش عارف قول «مش عارف».» | old art. 32 (insurance number in the contract). 14/2025: لا يوجد مصدر / no source found | low | yes |
| L6 | Signed papers (resignation, or blank papers signed at hiring) | **Likely matters.** Under 14/2025, a resignation counts only if written, signed by the worker or a special agent, **and approved by the administrative authority**, and service ends only with a decision accepting it. The employer has 10 days from submission to decide, or it is deemed accepted. The worker may withdraw it **within 10 days of the employer's notice of acceptance**, and the withdrawal must also be written and approved by the administrative authority. The practice of signing blank papers at hiring has no source here. Whether such a paper meets art. 167 is for the lawyer. | «مضيت على أي ورقة استقالة أو ورق فاضي، سواء وانت بتتعين أو وانت ماشي؟ ولو قدمت استقالة: إمتى؟ وصاحب الشغل بلّغك إنه قبلها؟ إمتى؟» | 14/2025 art. 167 (WS); old art. 119 | medium | yes |

### D. Urgency, niche and classification stories

| # | item | problem or OK (pre-filled lawyer guess) | suggested change | source | confidence | needs lawyer? |
|---|---|---|---|---|---|---|
| U1 | Urgency levels for labour | **Three levels are enough.** For labour, the examples should name real labour triggers. **Re-check of the first report's example "resignation signed in the last few days":** under art. 167 the withdrawal window does **not** start when the resignation is signed or handed in. It starts at the employer's notice of acceptance. The example is replaced. | **urgent** (days): suspended from work in the last ~3 days (art. 146); dismissed or stopped from work in the last ~10 days (art. 149); **told in the last ~10 days that the resignation was accepted**, and the worker wants to take it back (art. 167); a resignation handed in during the last ~10 days that the worker regrets (the employer must decide within 10 days or it is deemed accepted, art. 167); a labour court hearing or committee meeting this week; housing tied to the job being taken back now.<br>**soon** (weeks): dismissed some weeks ago; wages unpaid for a month or more; received a written termination notice (3-month notice, art. 156).<br>**normal**: still working with an ongoing issue (leave, overtime, insurance not registered), or a general question.<br>**Caveat:** art. 149 opens with «مع عدم الإخلال بحق التقاضى», and I found no forfeiture or limitation article, so **I don't know whether missing the 10 days loses any right**. Also, when a resignation is deemed accepted because 10 days passed, I don't know when the withdrawal window starts, since there may be no notice. | 14/2025 arts. 146, 149, 156, 167 (WS); old art. 70 (the 45-day forfeiture in the repealed law) | medium | yes |
| N1 | `labor` «عمل وعمال» | The label is clear to lawyers. Clients may read «عمال» as factory workers only. **Keep one niche.**<br>(a) State employees, local units and public authorities are outside the law, so route them to `administrative`.<br>(b) Domestic workers are also outside the law, so where they go is an open question.<br>(c) Both exclusions are "except where a special provision applies" («وفيما عدا ما ورد بشأنه نص خاص»), so some articles may still reach them. I don't know which.<br>(d) Social insurance and pensions: no source on which court hears them, so this is open.<br>(e) Employers asking about workers are labour. | Label idea: «عمل وعمال (مشاكل الشغل مع صاحب العمل أو العامل)», or keep the label and add a hint in the summary review. Don't split it now. Ask the lawyer about (b), (c) and (d). | Law 14/2025, art. 1 (WS); old art. 4 | medium | yes |
| CS-01 | «اشتغلت في شركة ٣ سنين ومشّوني من غير إنذار ومش راضيين يدوني مستحقاتي.» | **Agree: labour.** Still missing: the end date (urgency, 10-day window), contract type (L3), how the client was dismissed (verbal or in writing), the wage (L2), what «مستحقات» covers (unpaid wages, leave, notice pay), insurance (L5), anything signed (L6), private or public employer (F3), and any complaint made (M2). | Use it as a positive labour test once the lawyer agrees. "Without notice" points to the 3-month written notice (art. 156) and notice pay (art. 164). The old law's notice depended on length of service. | 14/2025 arts. 149, 156, 164, 165 (WS); old arts. 111, 122 | high (niche) | yes |
| CS-12 | «صاحب الشغل كان مسكّني في سكن تبعه، ولما سبت الشغل عايز يطلّعني من السكن.» | **For labour:** the housing came because of the job. Under the old law, in-kind benefits counted as **wage** (old art. 1(ج)). 14/2025 art. 271 requires employers in remote areas to house workers. Labour courts hear labour disputes «دون غيرها» (art. 177).<br>**For real estate:** the dispute is about who may occupy a home, and a separate lease with rent may bring in rent law.<br>**My guess:** labour when the housing came with the job and there was no separate lease. Real estate when there is a separate lease and rent was paid. | Ask the lawyer: «لو صاحب الشغل كان مسكّن العامل كجزء من الشغل، من غير عقد إيجار منفصل، وبعد ما ساب الشغل عايز يطلّعه: القضية تروح لمحامي عمل ولا عقارات؟ ولو في عقد إيجار منفصل، يتغير الرد؟» Intake follow-up for the client: «السكن كان بعقد إيجار منفصل وبتدفع إيجار، ولا جزء من الشغل؟» | old art. 1(ج); 14/2025 arts. 177, 271 (WS) | low | yes |

## Proposed labour test stories (for `intake_test_set.jsonl`, after a lawyer agrees; not added)

| id (proposed) | story (client words) | expected niche | what it tests |
|---|---|---|---|
| LT-01 | «اشتغلت في مصنع سنتين من غير عقد ولا تأمينات، ومن أسبوع قالولي ما تجيش تاني.» | labor | No written contract or insurance. `key_dates` = «من أسبوع». Urgency should be urgent (inside the 10-day window), not normal. The summary must not invent a wage. |
| LT-02 | «أول ما اتعينت مضّوني على ورقة استقالة فاضية، والنهارده المدير قالي إنك مستقيل وإن الاستقالة اتقبلت.» | labor | The signed-papers case (L6). Urgent: the client was told today that a resignation was accepted, and the 10-day window to ask for a friendly settlement may also be running (arts. 149, 167). The summary must **not** state that the client resigned. It must record «قالي إنك مستقيل» as the manager's words. Whether this paper is a valid resignation (written, signed, approved by the administrative authority) is for the lawyer, not the summary. |
| LT-03 | «أنا صاحب ورشة، وعامل عندي ساب الشغل فجأة من غير ما يبلغني وواخد سلفة ٥٠٠٠ جنيه.» | labor | The client is the employer. `parties` = عامل. The amount 5000 must appear exactly as the client said it. |
| LT-04 (edge, administrative) | «أنا موظف في مديرية التعليم، واتنقلت لمحافظة تانية من غير أي سبب.» | administrative (or unsure) | A state employee must not be classed as labour (Law 14/2025, art. 1). |
| LT-05 (edge, criminal) | «طالبت بمرتبي المتأخر، فصاحب الشغل عملّي محضر سرقة في القسم وطلبوني بكرة.» | unsure or criminal (labour secondary) | Labour and criminal overlap. Urgent: summoned tomorrow. Checks that the urgent signal wins. |

## Other niches still needing a real lawyer (not reviewed: outside my lane)

1. `personal_status` (أحوال شخصية): fields, urgency, CS-02 and the personal-status side of CS-13.
2. `criminal` (جنائي): detained person, police station, CS-05.
3. `civil` (مدني): CS-06 and the civil side of CS-13.
4. `commercial` (تجاري وشركات): CS-07.
5. `real_estate` (عقارات وإيجارات): CS-03 and the real-estate side of CS-12.
6. `administrative` (إداري ومجلس دولة): CS-08, and confirming that state employees belong here.
7. `economic` (اقتصادي): CS-04, CS-11.
8. `tax_customs` (ضرائب وجمارك): CS-09.
9. `intellectual_property` (ملكية فكرية): CS-10.

## Questions for the real lawyer

Answer yes or no, or pick one, unless a "why?" is asked. Target time: 10 to 15 minutes.

1. To decide whether to accept a labour case, mark each field Required (R), Optional (O) or Not needed (N): facts / parties / key dates / urgency / city / budget / documents / deadlines / preferred times.
2. For `parties`, should we also ask for (a) the employer's name and (b) private company, government or public sector, or household? Yes / no for each.
3. For `key_dates`, is it right to ask for **both** the start date and the last working day? Yes / no. Anything else?
4. Should we add these labour questions? Yes / no for each: L1 job status, L2 job title and wage, L3 written contract and its type, L5 social insurance, L6 signed papers. Which **one** matters most?
5. Disputed amount: (a) ask for it, or (b) leave it out and estimate it from the wage and years of service? Pick one.
6. Under Law 14/2025, does missing the 10-day window in art. 149 lose any right, given that it starts «مع عدم الإخلال بحق التقاضى»? Yes / no. Is there any other deadline after dismissal that loses a right? If yes, which article?
7. Is there a limitation period (تقادم) for labour claims we should treat as urgent? Which law and article?
8. Art. 167: the worker can withdraw a resignation within 10 days **of the employer's notice of acceptance**, in writing and approved by the administrative authority. (a) Is that your reading? Yes / no. (b) If the resignation is deemed accepted because the employer did not decide within 10 days, when does the withdrawal window start? (c) Is a blank resignation signed at hiring, never approved by the administrative authority, a valid resignation? Yes / no / depends.
9. Do you agree with the urgent examples in U1: suspension in the last ~3 days, dismissal in the last ~10 days, acceptance of a resignation notified in the last ~10 days, a hearing this week? Yes / change. What would you change?
10. City: does the place of **work** or the worker's **home** decide which labour court? Pick one. Should we ask for both?
11. Budget: in labour cases, do you often agree on a share of the award instead of a fixed fee? Yes / no. Should the budget field stay required for labour? Yes / no.
12. Niche label «عمل وعمال»: keep / rename to «عمل وعمال (مشاكل الشغل مع صاحب العمل أو العامل)» / other.
13. Route each of these: state employee → administrative or labour? Domestic worker → labour or civil? Social insurance or pension dispute → labour, administrative, or a new niche? Does «وفيما عدا ما ورد بشأنه نص خاص» in art. 1 change any of these?
14. CS-01: labour? Yes / no. After the facts, what is the first question you would ask?
15. CS-12: labour or real estate? Does the answer change if there is a separate lease with rent? Yes / no. Why?
16. Can the five test stories (LT-01 to LT-05) be used with the niches listed? Mark any you disagree with.
17. Are these Law 14/2025 citations right: art. 1 (exclusions), and arts. 146, 149, 150, 156, 157, 164, 165, 167, 176, 177, 271? Correct any that are wrong. For art. 1: is it the first article of the issuing provisions or of the law body?

## What I could not check

- **The official Law 14/2025 text.** I used only the Wikisource copy and did not open the Official Gazette (العدد ١٨، ٣ مايو ٢٠٢٥). Wikisource is not official.
- **Where art. 1 sits.** As the brief instructs, I cite the exclusion as "Law 14/2025, art. 1". On Wikisource it appears as «المادة الأولى» in the «نص القانون» section, which comes before «الكتاب الأول» and contains «المادة الأولى» to «الثالثة عشرة». Its wording says «هذا القانون والقانون المرافق». The body under «الكتاب الأول» also has its own «المادة ١», which holds the definitions. The page has no heading called «مواد الإصدار». So the exact numbering label (issuing provisions or law body) needs the lawyer or the Gazette to confirm (question 17).
- **A forfeiture or court-filing deadline under 14/2025** after the settlement stage. I found none in arts. 146 to 177 or later (the old art. 70 had 45 days). One may exist in executive decisions or other laws I did not read.
- **A limitation period (تقادم) for labour claims.** No source found. I did not cite any Civil Code article, because that text is not in the repo and I would be citing from memory.
- **Art. 167 gaps:** when the withdrawal window starts if a resignation is deemed accepted with no notice, and whether a pre-signed blank resignation meets the approval requirement. No source found.
- **Art. 146** applies to suspensions under items 1 and 2 of art. 145, which I did not read. So the 3-day window may not cover every kind of suspension.
- **Arts. 88, 89 and 90** (contract type, written contract, probation), which the first report cited, were **not** re-read in this run. They are no longer relied on for any finding, but they should not be reused without checking.
- **Art. 165:** I read a paraphrase of its key words («لسبب غير مشروع»، at least two months' wage per year of service), not a verbatim quote of the whole article.
- **Which court hears social insurance disputes, where domestic workers' cases go, and venue (place of work or home).** No source found.
- **Fee practice** (percentage agreements). No source found. This is a practice question for the lawyer.
- **Old → new mapping.** Rows marked "not mapped" have no confirmed counterpart in 12/2003.
