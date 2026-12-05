# Human-judgement scores of run `2026-11-13-gemini-t`

- Run settings (from the run's summary.md, written when the run was made): Model: gemini-embedding-001; thresholds (no answer, low confidence): (0.64, 0.66); top 5
- Run date (UTC): 2026-11-13 18:17; git commit of the run: 900b0d6; retrieval mode: text
- Judgements: evaluation/judgements.csv, 437 judged pairs; scored on 2026-12-05 10:33 UTC at git commit f2397df
- human = a hit is the first figure scored 2; computed only on questions whose figures are all judged
- The run's summary.md is not changed by this file.

| Scope | Metric rule | Questions | Hit@1 | Hit@5 | MRR@5 |
| --- | --- | --- | --- | --- | --- |
| own | auto (expected figure) | 42 | 0.881 | 0.929 | 0.905 |
| own | human (scored 2) | 42 of 42 judged | 0.929 | 0.952 | 0.940 |
| all | auto (expected figure) | 42 | 0.738 | 0.905 | 0.808 |
| all | human (scored 2) | 42 of 42 judged | 0.833 | 0.952 | 0.885 |
