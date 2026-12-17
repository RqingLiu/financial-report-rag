# Public validation receipts

[Supervisor D vs B](supervisor-bd-57.csv) covers 57 pairs, including 40 development turns and 17 previously examined regression turns. Match on panel and pair. Dialogue numbers restart per panel. Blank ratings identify boundary controls. Undelivered answerable turns carry zero for full-denominator analysis. See [scoring and resource use](../../docs/evaluation.md).

[Earlier Supervisor A vs B regression](supervisor-direct-17.json) contains 17 anonymized paired scores with seconds, token counts and ledger costs. [Interpretation and separate Critic study](../../docs/evaluation.md). Earlier receipts below describe historical releases.

- [41-case end-to-end baseline](baseline41.json): 2026-11-11 run and 2026-11-12 provisional offline review; all failures included, per-case status/score counts and source hashes. [Results and conditions](../../docs/evaluation.md). No raw answers/traces published.

- [Initial project guide release](project_guide_validation.json): historical 101-test validation, frozen dataset checks and publication boundaries.
- [49-turn frozen candidate live rerun](conversation49-candidate-live.json), [prior scoped planner rerun](conversation49-v5.json), and [initial baseline](conversation49-baseline.json) use the same development cohort and two clarification controls. The latest receipt includes per-turn rubric scores and rationales, numeric checks, exact source-span coverage, cache usage, provider costs, and trace hashes. [Stage and per-turn analysis](../../docs/conversation-results.zh-CN.md).
- [Conversation foundation](conversation_foundation.json): offline replay and fault tests. [Experiment design and historical results](../../docs/conversation-baseline.zh-CN.md).
- [Financial tools and Supervisor pilot](financial-workers-offline.json): same-question archived A vs fresh model-free B/C numeric comparison, fixed mixed/history receipts and a local PostgreSQL concurrency probe.
- [Model-backed Supervisor comparison](financial-model-supervisor.json): initial and final 63-pair runs, targeted 30-pair retest, and separate six-pair holdout. Includes per-turn rubric and numeric results, roles, timing, list-rate cost and runtime fingerprints.
- [Supervisor qualification](supervisor-qualification.csv) contains 201 scored executions from seven runs. [Scoring and overlap](../../docs/evaluation.md#supervisor-qualification--2026-12-14) explain why they cannot be treated as 201 independent questions.
- [17-turn Supervisor development audit](supervisor-development-17.json) covers five versions, model usage by stage, scores and structural controls. Two variants reuse saved calls. See the [measurement limits](../../docs/evaluation.md#model-time-and-coverage-audit).
- [Experiment evidence](experiments/README.md): source-hashed historical aggregates and per-question results;27 v2 arms recomputed without credentials.

- `release_validation.json`: correctness/clean-checkout tests, preserved original corpus, new document counts, actual scoped ANN plumbing checks and cost summary.
- `generalization_sources.json`: six Alphabet/Amazon source URLs, filing dates, hashes and parsed/chunk statistics.
- `trace_explorer_validation.json`: local UI/streaming contracts, browser checks and one bounded live full-query smoke.

The release smoke in `release_validation.json` stops before answer generation. The later trace-explorer smoke includes generation and checks citation-ID/output structure only. Neither is a held-out evaluation; numeric/semantic answer quality for the new companies remains unmeasured. A failed planner smoke before the schema-feedback fix is explicitly recorded rather than dropped.

Large local traces, paid responses, model messages, machine-specific audits and caches are excluded from this public tree. Existing development retrieval results and their conditions are documented in [evaluation.md](../../docs/evaluation.md).
