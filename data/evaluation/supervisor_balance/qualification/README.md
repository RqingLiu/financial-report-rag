# Qualification panel (retired)

The three-arm comparison is complete. Use this panel for regression only. It contains 11 dialogues, six follow-ups, five answerable turns per route and two evidence boundaries. The 28 source spans and 19 numeric checks have passed the local source audit. The questions, expected behavior and difficulty still need independent review. Do not count future runs as independent evidence.

Run the source audit from the project root with the local filing corpus available.

```sh
python -m finrag.evaluation.supervisor_cases --dataset data/evaluation/supervisor_balance/qualification
```

The manifest pins the source catalog, rubric, label file, input file, eight earlier suites and normalized development messages. This catches exact reuse after punctuation and case normalization. It cannot establish semantic novelty. Sign conventions, named rows and period columns are checked against the original filing text.

## Execution and review

1. Freeze the versions and common run conditions. Alternate the three arms across dialogues and start each dialogue with a fresh session. The runtime receives only the messages and cutoff in `inputs.jsonl`. Preserve the actual preceding answers within each arm. Keep source labels and scoring files offline.
2. After execution, call [supervisor_review.packets](../../../../src/finrag/evaluation/supervisor_review.py) with the dataset path and saved receipts. Each receipt contains `id`, `turn`, `trace`, `wall` in seconds and `usd`. The answer comes from the committed turn. Keep the files private. Shuffle packets and hide arm identities from reviewers.
3. Use the [five anchored dimensions](../../../../specs/009-answer-evaluation/contracts/whole_answer_rubric.json) and the existing `conversation_stages.score_reviews` format. Supply a verdict for every planned turn, including failures. Check attribution, scope, units and reasonableness against the cited sources. A number matching a table cell alone does not establish support.
4. Call `reviewed(packets, verdicts)` for one arm. Missing deliveries earn zero on answerable turns. Boundaries count toward strict passes only. Call `compare_panel(dataset, arms, ledger)` with the local ledger rows and three entries named `single`, `released` and `candidate`. Each supplies receipts, verdicts and a conditions dictionary with cache, publication, model, retrieval and limits. Record actual snapshot identifiers. The comparator checks equality of the supplied conditions. Verify them independently against the deployment configuration.
5. Report the [panel gates](../README.md) separately from the frozen 63-turn regression and load tests. A panel pass alone cannot certify production readiness. Do not reuse this cohort as independent evidence after inspecting its model results.
