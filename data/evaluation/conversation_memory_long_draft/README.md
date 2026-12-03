# Long-history conversation review draft

Four authored eight-turn conversations use local copies of public SEC filings. Families are separate from the 49-turn development suite. This draft is open for review. Future policy tuning on any of these conversations moves that entire family into development.

| File | Purpose |
| --- | --- |
| [review.zh-CN.md](review.zh-CN.md) | Complete user scripts with per-turn expected behavior, references, and state expectations |
| [inputs.jsonl](inputs.jsonl) | Initial cutoff and chronological user messages. Submit one message at a time from a fresh session |
| [labels.jsonl](labels.jsonl) | Scoring-only required behavior, dialogue anchors, expected state changes, source IDs, and numeric checks |
| [source_catalog.jsonl](source_catalog.jsonl) | Local parsed-block positions and content hashes for four canonical 10-Ks. The filing-date-only reference can support document eligibility |
| [intent_receipts.jsonl](intent_receipts.jsonl) | Fixed, prompt-hash-bound intent and source-row requests shared by the two offline arms |
| [summary_receipts.jsonl](summary_receipts.jsonl) | Fixed optional summary anchors and explicit correction links. The experimental arm checks the original user messages before admitting an excerpt |

The scored state identifiers are aliases for semantic definitions. Runtime IDs may differ. Timing, baseline snapshots, source identities and clarification choices are checked independently of answer phrasing. Short continuation turns can disclose enough scope for either arm to proceed, including after a failed memory probe. Case labels and future turns are available only to the evaluation harness after a runtime attempt. Alternative eligible filing references can pass when they support the same facts, periods, and reporting basis.

Feedback by turn ID should cover natural wording, intended scope changes, whether a clarification is necessary, and sufficient source support. Freeze the reviewed inputs and labels before selecting a memory policy. [State design, controlled experiment, and metric formulas](../../../docs/conversation-memory-evaluation.zh-CN.md).
