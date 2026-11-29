# Financial conversation dataset · E0 review draft

Version e0-review-v0.2. Authored questions with real SEC 10-K evidence. Review pending. The draft contains 12 development dialogues (36 turns) and one 13-turn stress dialogue, across five companies. Ten standard dialogues reuse evidence or intent families from the 41-case baseline. AWS and Google Cloud use new annotations from their FY2025 filings. The stress dialogue shares D04's family. All 13 dialogues are development material.

| File | Use |
| --- | --- |
| [review.zh-CN.md](review.zh-CN.md) | Read dialogues in order with reference answers, acceptable behaviors, financial scope, material errors and filing links. Leave comments by turn ID. |
| [inputs.jsonl](inputs.jsonl) | Per-dialogue initial disclosure cutoff and ordered user messages. Send only the current turn to a candidate system. |
| [labels.jsonl](labels.jsonl) | Resolved intent, expected scope and cutoff, prior-turn dependencies, response disposition, references and numeric checks. Filing metadata can establish a document’s eligibility independently of its body. Score after runtime. |
| [source_catalog.jsonl](source_catalog.jsonl) | SEC URL, accession, filing date, report FY, block locator, absolute parsed-document character offsets and hashes. Fact period is specified in the turn's reference. |
| [manifest.json](manifest.json) | File hashes, validation coverage and counts. |

## Review revision

On 2026-11-22 the user confirmed D07 as written and revised D05.T03 (answer filing eligibility from metadata), D09.T02 (give the supported boundary before any optional clarification), and S01.T02/T13 (use conversational phrasing). The full set remains a review draft.

## What was available

- F7 has 10 mock dialogues and 39 turns over fictional DEMO source material.
- The accepted Pilot includes three scripted clarification follow-ups. The baseline41 and Golden releases provide real filing evidence and mostly standalone financial intents.
- E0 v0.1 connects real filing evidence to sequential, contextual questions. Wording is authored. Future collected user turns carry different provenance.

## Construction and collection plan

1. **Review this batch.** Prioritize D05 (historical cutoff), D07 (formula continuity), D09 (when to clarify), D11–D12 (new source annotations) and S01 (old correction). Review question naturalness, date and scope, citation sufficiency and acceptable behavior. Record disagreements by turn ID, revise the draft, and rerun local validation. The remaining standard cases can be sampled first, then reviewed in full before freezing.
2. **Collect fresh dialogue families.** Start with 4–6 short research sessions from the project owner or consenting reviewers using the same filing catalog. Give each participant a research objective and ask them to type their questions naturally, with several real follow-ups. Optionally use an unscored walkthrough or public 10-K excerpts to support the session. Collect exact user turns, prior assistant messages when present, disclosure cutoff, intended scope and any explicit corrections. Remove identifiers before saving. Label provenance as user-authored or scripted and ask the participant to resolve material ambiguities after capture. Include a mixed supported/unsupported request, a subject switch and a correction to an older constraint. Each may be authored as a separate dev case if it does not arise naturally.
3. **Annotate from filing sources.** Attach minimal source spans for each claim or calculation, record actual fact periods and unit/basis, distinguish absence within the named corpus from a broader disclosure claim, and allow alternative valid evidence. For partial or clarification outcomes, document answerable portions and the missing information. Keep numeric tolerance separate from material errors such as wrong period, signs or units. The existing answer-quality rubric applies to factual answers. For gaps, refusals and clarification, annotate the specific acceptable user-facing behavior.
4. **Freeze a reviewed version.** Record reviewer decisions, source and dataset hashes, plus split and provenance. Keep related intents, dialogue variants and their stress versions together. Reserve fresh families before tuning and keep them sealed during policy selection. The AWS and Google Cloud drafts are new annotations within development. A separate collected and reviewed set is needed for an independent holdout.
5. **Prepare the evaluation handoff.** Use fixed reviewed prefixes to compare isolated rewrite and reuse decisions, then run closed-loop conversations with each arm's actual prior outputs. Log raw turn scope, rewrite changes, evidence checks, stop/clarify routes, answer quality, costs and failures. Reuse the existing rubric for completeness, truthfulness, evidence faithfulness, relevance and clarity. Add exact scope retention, forbidden source use, clarification recovery and cost per strict-success dialogue. All planned turns remain in the denominator. Confirm S01 exceeds the actual window or summary trigger before interpreting memory results. A reviewed semantic runner and cost preflight are later evaluation work.

The review draft is a separate bundle from the frozen datasets and F7 fixture schema. It is currently intended for reading and annotation. Machine checks on this revision cover file hashes, source identity and stored spans, cutoff eligibility, and explicitly listed Decimal calculations. Human review covers economic meaning, interpretation and acceptable alternatives.

See the [49-turn baseline and comparison design](../../../docs/conversation-baseline.zh-CN.md) for the experimental arms, audited coverage, offline checks and API-dependent results.
