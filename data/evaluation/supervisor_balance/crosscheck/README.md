# Cross-check set

This set measures performance on new questions over familiar annual filings after the first 17-turn confirmation set entered development. It contains 11 dialogues with six follow-ups, 23 cited source blocks and 18 numeric checks. The financial periods, accounting descriptions, source locators and arithmetic were checked against the local filings. Narrative labels await independent review.

| Expected work | Answerable | Boundary | Coverage |
| --- | ---: | ---: | --- |
| Data | 5 | 0 | Different year ends, inventory growth, gross cash spending, a non-adjacent fiscal comparison and a margin |
| Mixed | 5 | 0 | Four independent requests and one conditional explanation after comparing issuers |
| Research | 5 | 2 | Estimate changes, timing, government incentives, expense classification and insufficient information |

Only `inputs.jsonl` supplies user messages. Keep expected routes, source locators, material errors and reference amounts out of the planner and both workers. Verify source spans and arithmetic with the original reports available.

```bash
python -m finrag.evaluation.supervisor_cases --dataset data/evaluation/supervisor_balance/crosscheck
```

Run all three arms in rotated order in separate sessions with fresh application caches per dialogue. Compare all 51 slots and count failures. Apply the [existing rubric and promotion criteria](../README.md) without changing route labels or reweighting after seeing outputs. Report strict delivery and resources on 17 turns per arm. Use the 15 answerable turns for the five dimensions, including technical failures at zero. Record every numeric check, material error and source issue. Score anonymized answers before revealing arm identities. Keep provider cache hits visible and report sensitivity to removing one dialogue. Retire this set after reviewing live results.
