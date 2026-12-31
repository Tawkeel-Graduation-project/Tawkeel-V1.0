# Law sources and usage terms (SCRUM-581)

Where the laws in [`backend/data/laws/`](../backend/data/laws/README.md) come from, and whether we may use them. Checked on 11 December 2026.

> This is a student team's reading, not legal advice. A lawyer should confirm it before a public or paid launch.

## Short answer

**We can use the text of the laws.** Egypt's Intellectual Property Law 82/2002, Article 141, says copyright protection does not cover official documents, and names the texts of laws and regulations (نصوص القوانين واللوائح).

We keep to three rules:

1. **Use the official text only,** not a website's summaries, notes, translations or design.
   - **Exception, the Civil Code:** its base is WIPO Lex's compiled text, corrected from the 1948 Gazette scan. Four of its five later changes were read on legal or news websites, because we didn't have their Gazette issues. The laws that repealed articles 54–80 and 389–417 were named by one of those websites. We took only the wording or the fact of the change, and each record's `source` names the website.
   - **Exception, the personal status laws:** the text comes from the Gazette, but the three court rulings in its notes were read on websites (manshurat.org and mohamah.net).
2. **Name the source:** the Official Gazette (الجريدة الرسمية), with the issue and date.
3. **Don't bulk-download from the websites.** We took one PDF for each law, a scan of the 1948 issue for the Civil Code, and 11 more scans for the laws that amended the personal status laws.

## Sources

| Law | Official Gazette issue | Our PDF came from | Saved on |
|---|---|---|---|
| Labour Law 14/2025 | 18 (تابع), 3 May 2025 | **Not recorded.** A copy of the same issue is on [manshurat.org](https://manshurat.org/node/76603) | 30 Oct 2026 |
| Personal Data Protection Law 151/2020 | 28 bis (هـ), 15 Jul 2020 | [mcit.gov.eg](https://mcit.gov.eg/Upcont/Documents/Reports%20and%20Documents_1232021000_Law_No_151_2020_Personal_Data_Protection.pdf), the communications ministry | 30 Oct 2026 |
| Consumer Protection Law 181/2018 | 37 (تابع), 13 Sep 2018 | WIPO Lex, file `eg065ar.pdf` | 30 Sep 2026 |
| Civil Code 131/1948 | الوقائع المصرية 108 مكرر (أ), 29 Jul 1948 | Text: [WIPO Lex EG026AR](https://www.wipo.int/wipolex/en/legislation/details/8362), compiled to Law 55/1970. Fixes checked on a scan of the 1948 issue from [manshurat.org](https://manshurat.org/node/69432) | Text before 2026; scan 29 Dec 2026 |
| Law 25/1920, maintenance | الوقائع المصرية 61, 15 Jul 1920 | [manshurat.org](https://manshurat.org/node/879) | 30 Dec 2026 |
| Decree-law 25/1929, divorce and custody | الوقائع المصرية 27, 25 Mar 1929 | [manshurat.org](https://manshurat.org/node/12369) | 30 Dec 2026 |
| Law 77/1943, inheritance | الوقائع المصرية 92, 12 Aug 1943 | [manshurat.org](https://manshurat.org/node/12494) | 30 Dec 2026 |
| Law 1/2000, personal status procedure | 4 (مكرر), 29 Jan 2000 | [manshurat.org](https://manshurat.org/node/27318) | 30 Dec 2026 |
| Law 10/2004, family courts | 12 تابع (أ), 18 Mar 2004 | [manshurat.org](https://manshurat.org/node/7336) | 30 Dec 2026 |

- **Labour law:** our PDF has 112 pages and is 600 KB. Manshurat lists its download as 934.55 KB, so ours is probably a different file of the same issue.
- **Which labour text the chat uses:** `backend/data/laws/labor-14-2025.jsonl`, read by OCR from our own PDF (SCRUM-582). `docs/legal/inputs/law-14-2025.txt` comes from the manshurat copy and is only a reference for legal reviews; it is not loaded into the chat.
- **Civil Code:** the text is not from the Gazette. It is WIPO's compiled text, and every article was read against the 1948 Gazette scan and corrected from it (SCRUM-510; the list of fixes is in Esraa's data-layer repository, `civil_code/source_fixes.csv`). Changes the WIPO copy lacks (articles 377, 502, 747–771 and 874) were added. 502 was read on the Constitutional Court's own site; the others come from legal and news websites. None was checked on its Gazette issue. [The table](more-laws.md#where-the-text-comes-from) says where each was read.
- **Personal status laws:** the text was typed from the Gazette scans, and the laws that amended them came from the same website (11 more scans). Each record's `source` field lists its pages. Fingerprints of the 16 files are in Esraa's data-layer repository.
- The `access_date` field in the consumer records says 30 Oct 2026. The file was saved a month earlier, as in the table.

The PDFs are not in this repository. Esraa keeps them in her private data-layer repository (`gazette_pdfs/`); ask her for a copy. File fingerprints (SHA-256), to check a copy is the same file:

```text
labour    4e6dd6d27d1680dc36aa8767539aa24277306831f73eca3e0b0b08a4e96a62c0
personal  9b809f6d15e3ff0ccc83d152093d82f3e59620f9dd371d6d8a81b0824f5047fe
consumer  6f30d4da41cf69ff31c7bf59906af50d47356165d3ed917daf626f2b4e72e794
civil     4dacf6a1f9fe56c46ef21d0cf1bfd1e86388d8fb56f9f346fff6aa3c1ba5310c  (WIPO EG026AR)
civil-1948-scan  e8d8071153678ac0b2078798cfdaf68780321b8efee645eef5d3dcdc88fcb618
```

## What the law says

Article 141 of Law 82/2002, in [Arabic on Wikisource](https://ar.wikisource.org/wiki/%D9%82%D8%A7%D9%86%D9%88%D9%86_%D8%AD%D9%85%D8%A7%D9%8A%D8%A9_%D8%AD%D9%82%D9%88%D9%82_%D8%A7%D9%84%D9%85%D9%84%D9%83%D9%8A%D8%A9_%D8%A7%D9%84%D9%81%D9%83%D8%B1%D9%8A%D8%A9_%D9%81%D9%8A_%D9%85%D8%B5%D8%B1) and in [English on WIPO Lex](https://www.wipo.int/wipolex/en/text/190001):

- Official documents are not protected, whatever their language. The article lists laws, regulations, decisions, international agreements and court judgments.
- **One exception:** a *collection* of these documents can be protected if choosing or arranging it took creative work. So we must not copy a website's whole collection.

WIPO Lex lists later changes to Law 82/2002 (up to Law 178/2020), and Article 141 is not among them. We read a Wikisource copy and an English reference translation, not the Gazette page itself.

## What the websites say

| Website | Its terms | What it means for us |
|---|---|---|
| [manshurat.org](https://manshurat.org/node/21612) | Authors keep the copyright of their material, and permission requests go to them. No licence is given, and nothing is said about official documents. | Use only the law's text, and link to the page |
| [WIPO Lex](https://www.wipo.int/en/web/wipolex/info/terms-of-use) | Legal texts may be copied for academic, research and non-commercial use if the original source and WIPO Lex are named. No bulk downloading or selling of its data. | Fine for a graduation project, with credit |
| [mcit.gov.eg](https://mcit.gov.eg/en/Disclaimer) | Its content may be downloaded and copied for personal, non-commercial and informational use. | Fine for a graduation project |
| [mohamyeg.com](https://mohamyeg.com), a lawyer's website | Copyright notice. No terms of use found, only a privacy policy. | Used to compare the Civil Code and for the repeals of 54–80, 389–417 and 874(3). No text copied |
| [mohamah.net](https://www.mohamah.net/law/), a legal website | Copyright notice. No terms of use found, only a privacy policy. | Used for three court rulings: Civil Code 377, 1/2000 art. 21 and 25/1929 art. 20. Only what each ruling decided is used, in our own words |
| [dostor.org](https://www.dostor.org/4761321), a newspaper | «جميع الحقوق محفوظة». No terms of use found. | Used for one article of Law 155/2024. Only the fact of the repeal is used |
| [ghazylaw.com](https://ghazylaw.com), a law firm | All rights reserved. No terms of use found, only a privacy policy. | Same use as dostor.org |
| [kenanaonline.com](https://kenanaonline.com), a public portal | No terms of use found. | Used for the wording of Decree-Law 106/2011, an official text |
| [sccourt.gov.eg](https://www.sccourt.gov.eg), the Constitutional Court | No terms found on the ruling's page. | Used for one ruling. Court judgments are official documents under Article 141 |

The last six were looked at on 31 December 2026: the home page, plus the privacy page where there was one. "No terms found" means we didn't see any, not that copying is allowed.

**Before a paid launch:** WIPO Lex and the ministry allow non-commercial use only. Ask a lawyer whether those terms matter for a law's text, or get the PDFs again directly from the Official Gazette.

## Still open

- We didn't find or check any terms from the Official Gazette's own publisher.
- Where our labour PDF was downloaded is unknown.
- Later amendments to the Gazette laws are not tracked. For the Civil Code, the changes we found are added, and the list may be incomplete. For the personal status laws, ten amending laws and three court rulings are merged in, and that list may be incomplete too.
