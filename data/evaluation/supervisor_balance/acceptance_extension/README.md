# Route-balance acceptance extension

This held-out extension adds six answerable turns in five dialogues. Base questions, labels, sources and scored runs keep their original identities. The two suites may be pooled after both have a complete three-arm review with the same runtime and publication fingerprints.

| Answerable route | Base acceptance | Extension | Combined |
| --- | ---: | ---: | ---: |
| Data | 1 | 3 | 4 |
| Research | 2 | 2 | 4 |
| Mixed | 4 | 1 | 5 |

The base also contains two insufficiency turns. The combined comparison has 15 planned turns and 13 answerable turns. Keep both insufficiency turns in strict behavior counts.

| Dialogue | Scope |
| --- | --- |
| D36 | Same fiscal-year label across two issuers with different period ends, common display scale and signed comparison |
| D37 | Cash-flow YoY from one named filing, followed by the absolute change using the same filing and comparison column |
| D38 | Distinguish revenue backlog, amounts already deferred and future invoices |
| D39 | Distinct risks from delayed supply and below-forecast demand under purchase commitments |
| D40 | Combined net sales and an independent narrative about third-party revenue recognition |

The model-facing path reads only `inputs.jsonl`. The `labels.jsonl` references and `source_catalog.jsonl` pins belong to the evaluator. Arithmetic checks cover six requested numeric values. A source audit verifies raw filing identity, source spans and date eligibility. Human review of acceptance labels is pending.

```bash
python -m finrag.evaluation.supervisor_cases --dataset data/evaluation/supervisor_balance/acceptance_extension
```

The original balanced rubric, strict outcome and efficiency criteria apply. Report dataset-level scores and route denominators before pooling. The pooled set still offers limited coverage for any individual company or tool.
