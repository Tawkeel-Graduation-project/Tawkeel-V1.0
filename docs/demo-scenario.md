# January demo: script, accounts and checklist (SCRUM-443)

Part of SCRUM-289. The fallback plan (SCRUM-444) and the dry run (SCRUM-445) are separate.

## Read first: Labour Law 14/2025

**Not blocked by #545 or #546 (SCRUM-583).** `main` alone can load, search and cite Law 14/2025. Those branches only add the evaluation questions and script. Checked on 25 Dec 2026 with `main`'s own code on an empty database: 311 articles stored (298 + 13 issuing), one per article, and an answer citing «المادة 156» of «قانون العمل رقم 14 لسنة 2025». That check used stand-in embeddings and a stand-in model, so it proves the plumbing, not the quality of the live answer.

**Two things can still break the demo:**

1. **The loader's default is still the repealed Law 12/2003.** Always pass the file. From `backend/`, on a database with no articles yet:

   ```sh
   uv run python -m scripts.load_corpus data/laws/labor-14-2025.jsonl
   ```

2. **Loading 14/2025 does not remove 12/2003.** With both loaded, the assistant can cite the repealed law. The database set up in SCRUM-609 was loaded with the default, so expect both there. See what is loaded:

   ```sql
   SELECT source_name, count(*) FROM legal_chunks GROUP BY source_name;
   ```

   Only the two `14 لسنة 2025` rows (298 and 13) may be there. If 2003 is listed, load 14/2025 first, then remove the old law in one of two ways:
   - merge `feat/scrum-508-retire-labour-2003`; its loader removes 2003 by itself; or
   - run this once (it deletes 208 rows; `load_corpus` can load them again):

   ```sql
   DELETE FROM legal_chunks WHERE source_name IN
     ('قانون العمل رقم 12 لسنة 2003', 'قانون العمل رقم 12 لسنة 2003 (مواد الإصدار)');
   ```

**Still to do before the demo:** ask the demo question once with the real models and read the answer. No lawyer has checked the question or the article.

## The accounts

All people are invented. `python -m scripts.seed --demo` creates these four and nothing else; the password is whatever `DEMO_PASSWORD` was set to.

| Email | Who | Role in the demo |
|---|---|---|
| `client@demo.tawkeel.test` | ياسين الدهشوري | The client |
| `lawyer1@demo.tawkeel.test` | شيرين البنهاوي | Labour and civil, rating 4.7: listed first, accepts the case |
| `lawyer2@demo.tawkeel.test` | مازن الشرنوبي | Labour and commercial, rating 4.4: listed second |
| `lawyer3@demo.tawkeel.test` | رحاب السنهوتي | Family law, rating 4.9: **not** listed, although rated highest |

**There is no demo admin.** An admin can verify lawyers and read the audit log of real users, so step 8 uses a team member's own admin account, never one with the shared demo password.

**Kept apart from real users.** Nobody can register a `.test` address, so every account with one is invented: the demo ones (`@demo.tawkeel.test`) and the old development seed (`@tawkeel.test`). Their lawyers are never listed, matched or reachable for a real client, and the demo client sees only demo lawyers (`services/accounts/demo.py`).

Phone numbers are empty on purpose. `.test` addresses receive no email, so don't show "forgot password" with them.

## The case

An accountant at a private company in Cairo, on an open-ended contract since January 2022, is dismissed verbally with no written notice.

**The question** (`ret-029` in the retrieval evaluation set):

> شغال بعقد غير محدد المدة والشركة بلغتني شفوياً بالاستغناء عني فوراً، إيه مهلة الإخطار القانونية للإنهاء؟

**The answer must say:** written notice, three months before ending the contract, citing article 156. In the one real retrieval run on Law 14/2025 (12 Dec 2026, on the SCRUM-583 branch), article 156 came first. That run checked the articles found, not the written answer.

**Backup question** (`ret-012`, article 124, also first):

> بقالي سنة كاملة شغال في الشركة وعايز أعرف رصيد إجازاتي السنوية كام يوم بالضبط في القانون؟

## The script (about 9 minutes)

Use two browser windows that don't share a login (one normal, one private): the client in one, the lawyer in the other. Log both in beforehand and **keep the client logged in on stage**: a mistyped password in front of the audience can lock the account.

### 1. The client home, 0:00–1:00 (client)

| Do | The audience sees |
|---|---|
| Show the client home, already logged in as `client@demo.tawkeel.test` | The client home, «أهلًا بك في توكيل», with «لا توجد طلبات بعد» |
| Press «اسأل سؤالًا» | «المساعد القانوني» and four suggested questions |

Say: the assistant answers only from the text of the law, and shows the article.

### 2. Question and cited answer, 1:00–2:30 (client)

| Do | The audience sees |
|---|---|
| Paste the question above, press «إرسال» | The answer: three months' written notice |
| Press the «المادة 156» chip under «السند القانوني والمصادر المعتمدة» | The text of the article, from «قانون العمل رقم 14 لسنة 2025» |

Without a saved answer this takes 25–30 seconds on a CPU. Fill it by explaining why an answer without a source is refused.

### 3. Request a lawyer and intake, 2:30–4:30 (client)

| Do | The audience sees |
|---|---|
| Press «طلب محامٍ» under the answer | A window saying nothing goes to a lawyer without approval |
| Press «متابعة وبدء الطلب» | «وكيل جمع المعلومات» asks its first question |
| Paste the message below, send it | «ما جمعناه حتى الآن» fills in |
| Press «ليس لدي ما أضيفه» | «انتهت الأسئلة» or «اكتملت المعلومات», then the summary |

> أنا محاسب، وصاحب العمل فصلني شفوياً يوم 1 ديسمبر 2026 من غير أي إخطار مكتوب. شغال معاه من 1 يناير 2022 بعقد غير محدد المدة، ومرتبي 9000 جنيه، وهو شركة خاصة. أنا ساكن في القاهرة، والموضوع مستعجل خلال أيام، وميزانيتي لأتعاب المحامي في حدود 3000 جنيه، ومعايا نسخة من عقد العمل.

One full message keeps this short: the agent can otherwise ask up to 15 questions, each a model call. Keep the wording: the agent's fallback reads words such as «صاحب العمل» as a labour case and «شركة» as a commercial one.

### 4. Review and approve, 4:30–5:30 (client)

| Do | The audience sees |
|---|---|
| Scroll through «ملخص طلبك» | Each fact in its field; anything not said is «غير مذكور» |
| **Check «نوع القضية» is «عمل وعمال» and «الميزانية» says 3000.** If not, press «تعديل», correct it, «حفظ التعديلات» | The client can correct the AI |
| Tick the consent box, press «الموافقة على الملخص» | «تمت الموافقة على الملخص» |

A wrong case type or budget changes the list of lawyers in the next step.

### 5. Choose a lawyer, 5:30–6:30 (client)

| Do | The audience sees |
|---|---|
| Read the list | شيرين البنهاوي first, مازن الشرنوبي second, each with the reason |
| Choose شيرين البنهاوي, tick the consent box, press «إرسال الطلب إلى شيرين البنهاوي» | The request is «مُرسل» |

Say: the order comes from fixed rules (speciality, budget, rating, next free time), not from AI or payment. The highest-rated lawyer is missing because family law doesn't fit the case.

### 6. The lawyer accepts, 6:30–8:00 (lawyer1)

| Do | The audience sees |
|---|---|
| In the other window, open «صندوق الطلبات» | One request under «بانتظار ردك» |
| Press «عرض الطلب» | The approved summary only, not the private chat |
| Press «قبول الطلب», then «نعم، أقبل الطلب» | «قبلت هذا الطلب، وفُتح ملف قضية لهذا العميل» |
| Press «فتح القضية» | The case, now with the client's name and email |
| In «ملاحظاتك على القضية» type «طلب أصل عقد العمل وبيان المرتبات» and press «حفظ الآن» | «محفوظة» |
| Reload the page, show «سجل الأحداث» | Request sent, request accepted, case opened, notes edited, each with who and when |

Request accepted and case opened are saved at the same moment, so they can appear in either order.

### 7. Back to the client, 8:00–8:30 (client)

Open «طلباتي» and press «تحديث»: the request is «مقبول». The client has no case page; the case is on the lawyer's side only (G5 in [integration-plan.md](integration-plan.md)).

### 8. How we measure quality, 8:30–9:30 (admin)

In the client's window, log out and log in with a real admin account. «التقييم» opens: the saved evaluation runs, and one run's results. The saved prompt runs are on Law 12/2003; say so if asked.

### If time is short

Drop step 8, then the note in step 6. Don't drop step 4: approval before sharing is the point of the product.

## Steps that depend on open pull requests

**None of the steps above needs an open pull request.** Neither of these changes a screen, so there is nothing to click for them:

| PR | What it adds | If merged before the demo |
|---|---|---|
| #571 `/v1` | Versioned API paths; the old ones still work | Mention only; keep `NEXT_PUBLIC_API_URL` without `/v1` |
| #557 credits | Credit balance (backend only) | Check the demo client has enough credits; add its tables to the reset |

"Add its table" means `RESET_RULES` in `backend/scripts/reset_demo.py`: `test_every_user_linked_table_has_a_reset_rule` fails until each new table linked to a user has a rule. The credit ledger can't be deleted, so its rule must keep it and top the balance up. The notifications branch (SCRUM-570/571) changes that table's columns, but not how the reset clears it.

## Commands

From `backend/`, in a shell with `DATABASE_URL` and `DEMO_PASSWORD` set and `PYTHONPATH=..`:

```sh
uv run python -m scripts.seed --demo             # create or restore the four accounts
uv run python -m scripts.reset_demo --dry-run    # show what a reset would delete
uv run python -m scripts.reset_demo              # clean up after a rehearsal
uv run python -m scripts.reset_demo --yes        # the same, on a remote database: asks you to type its name
```

- `DEMO_PASSWORD`: 12 characters or more, chosen by the team and shared privately. Never commit it. The passwords already published in this repository are refused.
- Both commands print the database's host and name first. Read it.
- Both can be run again safely. They only touch accounts whose id **and** email are the demo ones, and stop without changing anything if another account uses either.
- The reset deletes the demo accounts' chats, the guest sessions they claimed, intakes, requests, cases, notes, meetings, documents and notifications, and signs them out everywhere: log in again afterwards. Audit events and consents stay, unlinked, with note text removed; a new run still starts with an empty timeline.
- A request between a demo account and a real person (possible only before the two were kept apart) is kept and reported.
- With `--yes` on a remote database, the reset asks you to type the database's name. Without a keyboard (a script, a scheduled job) it is refused.
- **A tunnel looks local.** Through `ssh -L` or a cloud proxy a deployed database is at `localhost`, so the reset runs without `--yes` and without asking. It still touches only the demo accounts, but read the printed name first, or use `--dry-run`.
- "Remote" means anything not certainly local: `PGHOST`, `PGHOSTADDR` and `?hostaddr=` count, and a connection service (`?service=`, `PGSERVICE`, `PGSERVICEFILE`) is never treated as local.
- Plain `scripts.seed` is for local development and refuses a remote database. It needs `ALLOW_DEV_SEED=1` even on a local one: its password is published in this repository.
- The backend image doesn't include these scripts. Run them from a laptop, with the deployed database's external URL. Never paste that URL in chat, tickets or screenshots (SCRUM-609).

## Pre-demo checklist

### The day before

- [ ] **Backend settings on Render:** `DATABASE_URL`, `JWT_SECRET_KEY`, `APP_ENV`, `CORS_ORIGINS` (with the site's address), `LLM_PROVIDER` (default `mock` gives canned answers), `LLM_MODEL` and its address or key, `EMBEDDING_MODEL`, `EMBEDDING_API_BASE`, `RETRIEVAL_MIN_SCORE`. With `APP_ENV=production`, also `EMAIL_PROVIDER=resend`, `RESEND_API_KEY` and an https `FRONTEND_URL`, or the backend won't start. With `LLM_PROVIDER=openai`, also the redaction keys. See [configuration.md](configuration.md).
- [ ] **`EMBEDDING_API_BASE` answers from Render.** Embeddings only work through Ollama, so it must run somewhere the backend can reach. Without it, legal questions can't be answered.
- [ ] **Frontend:** built with `NEXT_PUBLIC_API_URL`. If the login page shows «وضع تجريبي», it is in practice mode and nothing reaches the backend.
- [ ] **Migrations:** `uv run alembic upgrade head`.
- [ ] **Law:** only 14/2025 is loaded (see the top of this page).
- [ ] **Old seed accounts are gone or locked.** The SCRUM-609 steps ran the development seed on the deployed database. Its password is public, and one of its accounts is an **admin**. From `backend/`, with `DATABASE_URL` set to the deployed database, run `uv run python -m scripts.lock_seed_accounts --yes` (without `--yes` it only lists the accounts). It gives each one that still has the public password a random one and ends its sessions, and it unverifies every `…@tawkeel.test` lawyer. The demo accounts (`…@demo.tawkeel.test`) are not touched.
- [ ] **A real admin account for step 8.** The previous step locks `admin@tawkeel.test`. Check that a team member's own admin account can log in and open «التقييم». If there is none, register a normal account first; the app has no way to make it an admin, so someone with database access must set its `role` to `admin`.
- [ ] `scripts.seed --demo`, then one full rehearsal with a timer.

### 30 minutes before

- [ ] **Wake the backend.** Free Render services sleep after 15 minutes without traffic, and the first request then takes a while. Open `/health` until it answers, then every 10 minutes.
- [ ] **`/health` is not enough:** it doesn't check the database or the models. Log in once and ask the demo question once.
- [ ] **Read that answer:** three months, article 156, Law 14/2025. A good answer is saved and comes back at once, but the save is lost when the service sleeps or restarts; ask again after either.
- [ ] If the answer is wrong or missing, use the backup question or the fallback plan (SCRUM-444).

### 5 minutes before

- [ ] `scripts.reset_demo --yes`, last; type the database's name when asked. It clears the warm-up chat and keeps the saved answer.
- [ ] Log in to both windows. The client home shows «لا توجد طلبات بعد», the lawyer's inbox is empty.
- [ ] The question and the intake message are in a text file, ready to paste.
- [ ] **No wrong password attempts:** five failures lock that email for 15 minutes. Log in now, not on stage, and keep the client logged in.
- [ ] **If a demo email does get locked:** use the window that is still logged in, or wait the 15 minutes. Restarting the backend clears the lock at once, but it also loses the saved answer: ask the demo question again (25–30 seconds on a CPU), read the answer, then run the reset again.
