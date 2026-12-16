# Active evaluation data

[Evaluation framework and audit](../../docs/evaluation-framework.zh-CN.md) · [Frozen 40-turn development panel](scenario_development/review.zh-CN.md) · [Score policy](evaluation_policy.json)

Use `python -m finrag.evaluation quality audit` for the offline inventory and source checks. The 63-turn suite and previously opened Supervisor sets are regressions. The [locked scenario set](scenario_development/freeze.json) is for development only. It has an assistant review and independent arithmetic checks. It has no independent human sign-off. Its chronological `inputs.jsonl` is the only conversation input. Keep labels and reference spans offline. Do not publish unopened evaluation material.

## Single-turn lineage

| Entry | Role | Command |
| --- | --- | --- |
| [conversation_financial_draft/README.md](conversation_financial_draft/README.md) | E0 authored multi-turn questions grounded in actual SEC filings, pending review | Review the 12 standard dialogues and one long-history case by turn ID |
| [conversation_foundation/README.md](conversation_foundation/README.md) | Synthetic F7 state/source/fault contracts: 10 dialogues / 39 turns; not financial gold | `python -m finrag.evaluation conversations --output reports/current/conversation_foundation_example` |
| `golden_v2/` | Reviewed answers/qrels/numeric checks for 20 compound development questions | `python -m finrag.evaluation check-data --dataset compound` |
| `golden_v3/` | 81 canonical intent derivatives, with scoped answers/labels; pending review | `python -m finrag.evaluation check-data --dataset intents` / `build-intents` |
| [pilot/README.md](pilot/README.md) | Accepted pilot: 12 canonical + 12 raw mock + 6 boundary + 3 explicit clarification continuations | `python -m finrag.evaluation validate-set --dataset data/evaluation/pilot`; offline `diagnose` / `compare` |
| [pilot_review/review.md](pilot_review/review.md) | Original review packet; its original state/hashes are preserved | Later user acceptance and corrected scoring exports live in `pilot/`; independent reviewer originals stay local |
| `user_seeds_v2.jsonl`, `review_v2/review.md`, `review_v2/human_review.jsonl` | Inputs actually read/hash-checked by the compound release recipe | No separate daily command |
| `golden_v1.jsonl`, `freeze_v1.json`, `ragas_reference.jsonl` | Small earlier-release hash anchors checked by the compound release manifest | No live use and no separate v1 runner |

For these single-turn evaluations, only `retrieval_queries.jsonl` enters the runtime. `golden.jsonl`, `rubrics.jsonl`, `numeric_checks.jsonl`, `reference_answers.md` and `evidence_catalog.jsonl` are offline labels/reference material. Parent `answer_specs.json`/`label_specs.json` and child `split_specs.json` feed intent construction. Version names describe annotation lineage, not chunking algorithms.

The two scripts `scripts/build_golden_v2.py` and `build_golden_v3.py` are retained because these datasets are still active; the CLI gives them purpose-based names. The reviewed compound recipe retains its original filename/hash. Do not edit released answers or replace their historical scores. The intent draft may be rebuilt and re-reviewed, but derivatives are not independent new samples.

Unused prompt templates, old annotation drafts, old research drivers and the full archive were deleted. There is no current dependency on those directories. Natural raw-query pairs and independent new-company holdout labels are still to be collected.

- [41-case baseline](baseline41/README.md): selected half of the 81 canonical intents, accepted corrections plus source/rubric audit and a complete-round cost gate. This is a known regression subset of the canonical intents.
