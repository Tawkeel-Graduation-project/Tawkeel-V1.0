# Prompt eval: qwen2.5-14b-2026-12

- Model: `qwen2.5:14b`
- Date: 2026-12-29 18:16 UTC
- System prompt sha256: `83a71b5cf7c96e68`

| Metric | Value |
|---|---|
| First-try parseable JSON | 28/28 (100%) |
| First-try valid (schema + sources) | 28/28 (100%) |
| Final status accuracy | 25/28 (89%) |
|   expected answered | 20/20 (100%) |
|   expected needs_clarification | 0/3 (0%) |
|   expected no_source | 5/5 (100%) |
| Gold article cited (positives) | 20/20 (100%) |
| Citation precision (gold / all cited) | 20/24 (83%) |
| Citation precision, positives only | 20/20 (100%) |
| Unsupported claims | 1 |
| Fallbacks (no answer) | 0 |
| Repairs (>1 attempt) | 0 |
| Outputs with colloquial terms | 0/28 (0%) |
| Latency p50 | 7.4 s |
| Latency p95 | 22.6 s |
| Tokens in / out | 40,323 / 3,146 |

## Status misses

| Case | Expected | Got |
|---|---|---|
| clar-01 | needs_clarification | no_source |
| clar-02 | needs_clarification | answered |
| clar-03 | needs_clarification | answered |
