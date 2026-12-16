# Prospective confirmation set

This set contains 11 conversations and 17 turns grounded in published annual filings. The earlier 15-turn comparison has already informed development. Score the two sets separately.

| Expected route | Answerable | Evidence boundary | Main checks |
| --- | ---: | ---: | --- |
| Data | 5 | 0 | Peer growth, signed amounts, percentage points, gross cash outlays |
| Mixed | 5 | 0 | Four independent jobs and one job where the amount decides whose explanation to retrieve |
| Research | 5 | 2 | Accounting policies, attribution, sensitivity and limits on inference |

The cohort includes six follow-ups, 21 source blocks and 20 numeric checks. Eleven dialogues remain a small sample. No normalized question duplicates occur among the 63 chronological turns and 42 prior supplemental turns. Five reference blocks also appear in the prior supplements. The same issuers and some financial skills recur. This measures new questions over familiar documents. It does not test unseen issuers. Narrative labels await independent human review.

Run the audit with the original filing corpus available.

```bash
python -m finrag.evaluation.supervisor_cases --dataset data/evaluation/supervisor_balance/confirmation
```

The model receives only the current message, date and its own prior session. Keep the rubric, expected route, numeric checks and source locations outside the runtime. Compare the original workflow, released Supervisor and candidate using the same publication and limits. Rotate execution order and start with a clean application cache per dialogue and arm. Log provider cache hits separately.

Freeze all 51 attempt slots before generation. Retain failures, review shuffled answers against cited sources and report strict delivery for all 17 turns per arm. Score the five rubric dimensions on 15 answerable turns, including zero for failed delivery. Give equal weight to the three expected routes. Report numeric checks, material errors, provider tokens, p50 and p95 latency separately. Keep the [existing promotion requirements](../README.md), including the separate historical comparison. All five candidate dimensions must exceed 80. The cohort is retired from independent use after inspection of live answers.
