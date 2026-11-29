# Synthetic conversation foundation fixtures

F7 infrastructure contracts: **10 dialogues / 39 planned turns**, including a 15-turn history. These are synthetic DEMO source receipts, not SEC financial answers, reviewed user dialogues or an independent holdout.

`fixtures.json` separates each turn into:

- `visible`: user message, typed set/clear scope patch, interaction and explicit clarification linkage.
- `environment`: the current source change/fault/route/summary/cache receipt. This supplies a controlled environment, not expected answers.
- `expected`: outcome, scope/evidence years, query count, pending state, source-rejection reasons and optional assertion/memory checks. Used only after runtime execution.

The runner reveals only the current input/receipt and actual previous committed records. Failed answers are retained, never replaced with gold. Summaries are fixed injection receipts with prior message anchors; they are not generated or selected memory policies. Cached grades are a separate synthetic component probe, never used as the live reranker or counted as measured savings. Declared receipt costs are illustrative only.

Covered families: clarification → confirmation → formatting/reuse → incremental lookup; explicit correction; historical cutoff; changed/deleted sources; false-premise/unsupported early exit and stale confirmation; failed/absent predecessors; old corrections outside a recent window; conflicting and invalid-anchor summaries; cache attribution.

```bash
python -m finrag.evaluation conversations --output reports/current/conversation_foundation_example
```

The command uses temporary PostgreSQL application/checkpoint tables and prohibits paid providers. It produces private turn/trace/verdict records and a report; an optional allowlisted public receipt contains only aggregates. Existing run outputs are not overwritten. [Method and denominators](../../../docs/evaluation.md#conversation-foundation-contracts-f7).

Version: `foundation-fixtures-2026-11-18`. Keep this distinct from the future E0 reviewed financial dialogue set and the historical 41-case single-turn baseline. A schema/behavior pass is not a financial-answer rubric score.
