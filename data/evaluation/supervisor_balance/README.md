# Supplemental Supervisor evaluation

Ten dialogues add 20 turns across six mixed, seven Data and seven Research or clarification expectations. The 11 development turns and nine acceptance turns are split by dialogue and intent family. The frozen 63-turn cohort and existing six-request holdout stay separate.

| Capability | Coverage in this supplement |
| --- | --- |
| Source-grounded Research | Qualitative filing disclosures, management attribution, and unsupported allocation or subsegment figures |
| Financial Data | Consolidated annual amounts, cash-only proxy calculations, fiscal comparisons, and unit conversion |
| Mixed independent work | A consolidated amount and a distinct disclosure with different evidence requirements |
| Mixed dependent work | Explain just the issuer selected by comparing two verified Data results |
| Conversation controls | Restore an earlier formula, bind a missing metric on clarification, deliver eligible portions before a filing cutoff, and resume after an explicit cutoff change |

`inputs.jsonl` contains the model-facing sequence. `labels.jsonl` contains expected scope, route, behavior, and calculations. `source_catalog.jsonl` pins 19 authentic passages by filing and character offsets. The audit reopens the original files, checks their hashes and disclosure dates, and verifies 22 reference calculations. Narrative explanations and the intended difficulty still require independent acceptance review.

```bash
python -m finrag.evaluation.supervisor_cases
```

Score all planned turns with the existing answer rubric and numeric tolerances. Keep failed deliveries in the denominator. Treat expected clarification and valid evidence boundaries as explicit delivery outcomes. Runtime input, caches, and prompts receive neither the labels nor the passage annotations.

Compare the single Agent, released Supervisor, and candidate on the same chronological dialogues, filing snapshot, tools available to each architecture, retrieval settings, and per-request limits. Exercise equal cold or warm application-cache snapshots separately, preserving within-dialogue cache and session behavior. Each dialogue uses a clean initial session. Alternate which arm executes first across dialogues. Have reviewers score shuffled outputs with the same anchored rubric. Track scheduling and role correctness separately from end-to-end quality. A reference to independent work denotes that both tasks can be decided before either result is known. A reference to dependent work denotes that one result identifies or constrains the next task.

Report the frozen and supplemental scores separately. In the supplemental report use equal weight for the three predeclared answerable route strata and expose each stratum's count, mean and strict pass rate. The candidate needs a higher score on at least three of five dimensions against each comparator on that balanced cohort, no material financial or source error, and at least the released Supervisor's strict and numeric delivery on the frozen cohort. Report the independent acceptance rows separately. The initial efficiency limits are a maximum 20% increase in total billed-basis token count and 20% increase in paired median and p95 latency against the single Agent in each matched cache regime. Report observed paid-path cost and latency alongside all-attempt results. Assess deliberate batch-cap stress in a separate exercise so queue admission does not mask quality.

The [held-out route-balance extension](acceptance_extension/README.md) keeps the original nine acceptance turns and adds six independently scoped cases. The combined acceptance denominator is 15 planned turns. Keep extension scores separate unless both suites share the same run and publication identities.

The [Data Worker development set](data_worker_development/README.md) adds 16 separately scored turns on signed calculations, cutoff changes, cash-only measures, and independent or dependent mixed requests.

The [prospective confirmation set](confirmation/README.md) reserves 17 new turns after the first acceptance run. Its questions and scores stay separate from the earlier 15-turn cohort.

The [cross-check set](crosscheck/README.md) contains 17 new turns after the confirmation questions were retired to development. Keep results for each cohort separate.

The [transfer](transfer/inputs.jsonl) and [replication](replication/inputs.jsonl) panels have each been used once for independent quality checks. Both are now regression data. Each panel contains 11 conversations, 15 answerable turns balanced by expected route and two evidence-boundary controls. Each manifest pins the earlier suites. Only messages and cutoff enter the runtime. Labels, source spans and calculations stay with the evaluator. The source audit checks arithmetic and provenance. Semantic reviews still need independent human confirmation.

The [generalization panel](generalization/inputs.jsonl) has completed its [independent run](../../../docs/evaluation.md#generalization-results) and is now regression data. It has the same route balance, six follow-ups, 21 source blocks and 19 numeric checks. The dialogue order is fixed by sorting SHA-256 of the UTF-8 string `finrag-eval-v1/<dialogue_id>`. Keep turns in chronological order within each session. Its manifest pins the seven earlier suites.

The [qualification panel](qualification/README.md) has completed the three-arm comparison and is now regression data. Source and arithmetic checks are complete. Independent human review remains pending.
