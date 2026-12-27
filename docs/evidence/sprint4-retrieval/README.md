# Sprint 4 retrieval and citation evidence

Copied from Esraa's private data-layer repository on 12 Dec 2026, so the numbers in [retrieval-and-citations.md](../../retrieval-and-citations.md) can be checked:

- `citation_rubric.md`, `citation_review.csv`, `citation_report.md`, `answers.jsonl`: the SCRUM-283 citation check (66 claims from 20 answers).
- `teammate_check.csv`: Esraa's blind check of 20 claims (labels S, P, U). The note on row 20 lost its Arabic letters when the file was first saved, so only its label is usable.
- `questions.csv`, `results.txt`: the 20 questions and the SCRUM-316 chunk comparison (448 vs 840 chunks).

Links inside these files to scripts or the corpus (`search.py`, `generate.py`, `corpus/`) point to that private repository; the law text itself is in [backend/data/laws/](../../../backend/data/laws/). The answers were generated with Gemini on invented questions, for evaluation only.
