# Data Worker development cases

The set contains 16 turns in 13 dialogues about AMD, Amazon, Alphabet, Micron and NVIDIA. It is a separate development cohort. The frozen 63 turns and both independent acceptance splits retain their existing identifiers and references.

| Expected route | Planned turns | Answerable turns | Coverage |
| --- | ---: | ---: | --- |
| Data | 9 | 8 | Gross margin and percentage points, signed profit changes, a negative-base growth guard, cross-company cash-flow comparison, ending inventory, cutoff changes and cash-only free cash flow |
| Data and Research | 4 | 4 | Two dependent reconciliations and two independent disclosure requests, with separate numeric and narrative requirements |
| Research | 3 | 2 | Segment versus consolidated measures, a reported aggregate that cannot be split, and cash flow versus net income |

`inputs.jsonl` is the runtime input. `labels.jsonl` contains the reviewer-only expected route, scope, outcome, ambiguity, source requirements and tolerances. `source_catalog.jsonl` pins 19 blocks to published original filings. The manifest fixes the content hashes and the existing answer rubric.

```bash
python -m finrag.evaluation.supervisor_cases --dataset data/evaluation/supervisor_balance/data_worker_development
```

The source audit checks 26 numeric criteria. A separate provider-free run executed 17 typed tool checks against the published `annual-facts-v2` version, including the cutoff and negative-denominator guards. It starts from verified tool calls to isolate the Data worker. Planner routing and final answer quality require their own measurements.

Use the same input, source snapshot, limits, tools and rubric for each architecture. Report the three expected-route groups separately and give each group's answerable mean equal weight in the route-balanced score. Count all 16 turns toward strict behavior, including the two evidence-boundary cases. Keep routing correctness, numeric correctness, mixed ownership, call cost and latency visible beside the rubric. Report this development supplement separately from held-out acceptance.
