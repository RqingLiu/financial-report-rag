# Implementation and evaluation plan

**F0–F7 implemented offline — 2026-11-18.** Requirements: [spec.md](spec.md). Delivery sequence: [tasks.md](tasks.md). Storage/contracts, offline orchestration, clarification/evidence plumbing and the local conversation UI/API are validated. F7 runner/reporting is validated; semantic policy experiments below remain planned.

## 0. What is decided now and what experiments must decide

| Fix in the overall design | Leave configurable until measured |
| --- | --- |
| Durable full transcript, separate conversation/turn state, source/scope provenance, correction precedence and clarification recovery | Which history is injected: full append, window, summary-only or summary plus window |
| Bounded memory/source inputs, source validity, one ledger, execution caps and per-turn reset | Window length, summary trigger/budget/update cadence and summarizer model |
| Raw/resolved/search queries stored separately; preserve intent and clarify material missing information | Unchanged/always/conditional rewrite; share the existing planner or add a classifier only when justified |
| Evidence revalidation and explicit per-need gaps | Always retrieve, reuse only when complete, or retrieve incrementally when partial |
| Source mappings, financial qualifiers and unchanged final-answer rubric | Extractive/abstractive compression, pre/post-rerank placement and K40/60/80 |
| Record decision/skip reasons, actual tokens/costs, failures and regressions | Thresholds and optional binary helpers; no unconditional deployment or extra calls |

The first implementation supplies interfaces and baseline behavior, not an untested “best memory” choice. Persisted complete history is not deleted to implement a prompt window. Policy interfaces return: a memory view with source message IDs/version/tokens; a resolution with raw/standalone question, scope delta and rewrite/clarification reason; and a retrieval decision with validated reusable references and missing targets. Record policy/model/prompt IDs, limits and fallback. An implemented interface does not automatically enable every policy.

Each turn checks current intent/scope and evidence applicability. A self-contained question can keep its wording; a contextual reference may need resolution; missing decisive information requires clarification. Validate these outcomes instead of maintaining a hardcoded phrase vocabulary. Deterministic checks can handle explicit validated UI actions and exact metadata; semantic resolution can share the current API planner. “Check every turn” does not mean “pay for a separate rewrite call every turn.”

## 0.1 Foundation first: reviewable implementation work packages

**Authorized increments:** F0–F3, followed by F4–F6 with offline mock validation and a running page; F7 was approved/completed offline on 2026-11-18. Policy/model selection and paid evaluation remain a separate track. Reviewing dialogue labels is not a prerequisite for building storage and contracts. F0–F3 are now implemented; the receipt below records checks and limitations.

| Package | Concrete deliverable / likely files | Dependency | Provider-free acceptance |
| --- | --- | --- | --- |
| F0 baseline and execution boundary | Record current tests/entrypoints/schema/defaults/ledger identity; define conversation feature flag off by default and provider injection boundary. Reuse current dependencies and inspect PostgreSQL-checkpointer compatibility before pinning anything. | None | Existing single-turn contracts pass. Tests can prohibit external provider requests. No production source/index or money-ledger change. |
| F1 state and policy ports | Extend `agent/state.py`; put small conversation/policy contracts in `agent/conversation.py` initially. Define IDs/revision, scope patch, pending clarification, evidence refs, raw/resolved/search queries and policy IDs/results. | F0 | Serialization, latest explicit corrections, clearing exclusions, request/context separation, per-turn reset and no client/secret serialization. No heuristic pronoun resolver is presented as general rewrite. |
| F2 persistence and checkpoints | `serving/conversations.py`: three application tables and explicit versioned setup/inspection on existing PostgreSQL; compact checkpointer adapter compatible with locks. Extend the existing CLI rather than adding a new maintenance entry script. | F1 | Disposable namespace: create/read/paginate, append-only transcript, atomic terminal commit/revision, restart, two conversations isolated. Dry-run and schema allowlist; no auto-DDL on web startup or modification of filing tables. |
| F3 lifecycle and graph shell | ConversationGraph coordinator with injected planner/retriever/memory ports; hand existing runner a single validated plan, trace and RunControl. Refactor lifecycle/finalization handoff only as needed. | F1, F2 | New turn gets fresh counters/deadline; shared ledger; no duplicate planning/finalization; one active turn, idempotent retry, revision conflict, cancellation and crash/unknown billing handling. No automatic paid-node replay. |
| F4 clarification and artifact plumbing | Persist/resume `pending_clarification`, scope revisions and evidence-ref registry; source rehydration/identity/span checks and citation remapping interfaces. Stub decisions exercise reuse/missing/full branches. | F3 | Confirm, correct, abandon or supersede a question; stale confirmation fails clearly. Missing/out-of-scope/changed source rejects reuse. Tests do not equate metadata validity with semantic support. |
| F5 conversational API | New conversation/turn-stream/status/history endpoints in `serving/api.py`; keep `/query` and `/query/stream` contracts. Admission, ownership/revision checks and disconnect/cancel propagate through the same lifecycle. | F3; recovery cases need F4 | API tests prohibit providers; duplicate submission returns the existing turn, 409 conflicts before dispatch, restart/history safe, no arbitrary file/SQL/source access, terminal failure remains visible. |
| F6 frontend and trace wiring | Extend existing static JS modules and safe explorer projections with conversation selector/messages/clarification response and per-turn workflow/state/code/cost. Reuse current SSE transport. | F5; may develop against fixtures | Label mocked/recorded/live mode; show raw/resolved query, selected policy, scope and skipped/new/reused work. No new request on page load/replay/reconnect, and no fake financial answer from stubs. |
| F7 experiment-ready offline harness | Extend `evaluation/` with chronological conversation fixtures, interchangeable memory/rewrite/retrieval/evidence policies, frozen input/config identities, resource-event aggregation and per-turn/per-conversation reports. | F1; end-to-end fixture checks need F3–F5 | Fixed-receipt transcripts reproduce route/state/call-count outcomes and expose failures; mock costs are labelled, not claimed savings. Cold/warm replay separated; real-model switches remain explicit and budget-gated. |

### First usable foundation slice

Build F0–F3 first: create a conversation, append a turn, run an injected deterministic workflow, commit a terminal result, reload it and reject a duplicate submission. Next add F4–F6 for a visible clarification/recovery demonstration. The fixture transcript contains no real generated financial answer and clearly shows zero provider calls. F7 infrastructure can be developed alongside API/UI once contracts stabilize; it does not require a fully reviewed financial Golden dataset.

Do not split into new services or create a new policy folder for every experimental variant. Initially reuse `agent/state.py`, add `agent/conversation.py` and `serving/conversations.py`, and extend existing API/UI/evaluation modules. Split files only after concrete responsibilities justify it. Migration SQL may stay with the repository adapter as in existing database code; no new migration framework is required for this small increment. Checkpointer-owned tables are initialized explicitly and isolated from immutable source/publication tables.

### What the foundation deliberately does not select

- Memory ports can return full/window/summary views; an injected fixture or simple explicitly named reference policy proves wiring, not quality. No unmeasured summary model/trigger becomes default.
- Resolver ports record raw/resolved/search queries and routes. A pass-through or scripted fixture must not claim to resolve arbitrary contextual user language.
- Evidence plumbing validates identities, spans and scope and can fetch referenced source text. Semantic applicability, reliable per-need support and the R0/R1/R2 policy decision need the next track.
- Incremental retrieval has a typed gap-job/merge interface and fixtures first. New live query planning, reuse scoring or retry behavior is not silently enabled by installing persistence.
- Existing APIs can later be used in an explicitly enabled conversation mode under unchanged controls, but this foundation acceptance does not authorize a real call or certify conversational financial quality.

### Foundation completion gate

Map each scenario to planned tests (for example `test_conversation_state`, `test_conversation_repository`, `test_conversation_runtime`, `test_conversation_api`, `test_conversation_evaluation`) without duplicating tests solely to mirror implementation. Unit tests use injected model/tool receipts and temporary ledgers; database integration uses disposable application/checkpoint namespaces. Freeze the active corpus/config and preserve the real ledger. Confirm no state/citation crosses conversations, no duplicate paid operation is dispatched, and old single-turn tests/packaging/links remain valid. No paid rerun of the 41 cases is required for this gate. Report implemented foundation contracts separately from untested policy quality.

### Independent policy/evaluation track

| Package | Deliverable | When it becomes a blocker |
| --- | --- | --- |
| E0 dialogue data | Draft/review the 12 financial conversations, long-history corrections and route/answerability/reference labels. | Required before semantic policy comparisons; not before F1–F6. |
| E1 reference policies | Implement named H/Q/R control policies behind the F1 interfaces, with exact prompt/model/trigger settings and explicit fallbacks. | Requires stable ports; no production winner chosen. |
| E2 offline probes | Fixed-prefix memory/route tests, cached-grade TopK/context replay, source-map/number/header preservation and cost preflight. | Required before any real experiment; replay does not prove new model output. |
| E3 real paired pilot | After reviewed data and whole-round cost authorization, measure chronological closed-loop quality and all API costs. | Only this stage can justify semantic/cost improvements. |
| E4 promotion | Select measured policies, inspect regressions, preserve safe fallback and update current architecture/UI/README. | Required to describe a candidate as the conversational default. |

## 1. Architecture and current-code integration

Retain the existing bounded financial TurnGraph and APIs. Add a small persistent ConversationGraph around it; it is graph composition within the same agent, not a subagent or a second budget owner. Persist compact conversation state with a LangGraph PostgreSQL checkpointer, using a server-issued conversation ID as `thread_id`. Keep large per-turn candidates/context in the current ephemeral execution and private trace store.

Proposed flow:

```mermaid
flowchart TB
    Input["New turn + conversation/revision/idempotency IDs"] --> Load["Load committed state and bounded memory"]
    Load --> Resolve["Resolve scope/ellipsis + one bounded turn plan"]
    Resolve --> Route{"Validated action"}
    Route -->|"clarify / unsupported"| Short["Typed response / pending clarification"]
    Route -->|"transform"| Transform["Reformat prior content; add no facts"]
    Route -->|"reuse / missing / full"| Reuse["Rehydrate and validate existing evidence"]
    Reuse --> Missing{"Evidence gaps?"}
    Missing -->|"yes"| Search["Existing retrieval/fusion/rerank for missing targets"]
    Missing -->|"no"| Build["Shared-budget context assembly"]
    Search --> Build
    Build --> Gate{"Per-need evidence sufficiency"}
    Gate -->|"supported portions"| Answer["Existing cited generation + validation"]
    Gate -->|"insufficient / conflict"| Limits["Specific limitations or clarification"]
    Short --> Commit["Commit turn, scope, evidence refs and memory revision"]
    Transform --> Commit
    Answer --> Commit
    Limits --> Commit
```

| Area | Planned change / trade-off |
| --- | --- |
| `agent/state.py`, new `agent/conversation.py` | Compact conversation model and coordinator. Same RunControl/Trace passed into existing runner; per-turn state is created anew. Map total executed graph steps against the existing node cap before coding; collapse trivial helpers rather than silently increasing limits. |
| `agent/planner.py`, `scope.py` | Extend structured planning with resolved question, action, scope delta/provenance and reuse/missing need targets. Pass a validated, input/catalog-bound prepared plan to the inner runner so planning is not paid twice. Preserve original user wording in generation and traces. |
| `agent/runner.py`, `graph.py`, `nodes.py` | Accept trusted prepared-plan/evidence handoff through application code, revalidate at entry, preserve single-turn operation and one budget owner. Outer graph nodes and nested stages share identity; no competing finalizers. |
| New `serving/conversations.py` | Application repository using the existing PostgreSQL service; idempotency/revision checks and transactional commit. No new vector database, queue or public exposure. |
| `retrieval/search.py`, `selection.py`, `evidence.py` | Retrieve missing targets; merge/re-grade only as required for the new question; rebuild per-turn citations and source maps. Union stays within existing 512-candidate/Top80/8K-evidence/24K-input limits. Reused items consume the same final budget. |
| `serving/api.py`, `static/js/*` | Add conversation/turn entry and safe history pagination; retain `/query` and `/query/stream`. UI displays inherited scope, pending questions, skipped retrieval, evidence origins and actual usage. |
| `evaluation/dataset.py`, `run.py`, `benchmark.py`, `rubric.py` | Add conversation-aware chronological runner and case adapters; reuse unchanged financial scoring. Separate component replay from actual closed-loop dialogue. |

Current locks include LangGraph/checkpoint core, but not the PostgreSQL checkpointer adapter. At implementation time pin a version compatible with the existing locks, validate in an isolated environment, and test schema setup on disposable tables first. The F0–F3 increment pinned and additively installed adapter 3.2.1 / pool 3.3.1 after isolated import checks; existing LangGraph/checkpoint/psycopg versions were preserved. Do not copy latest documentation event APIs blindly into the pinned runtime.

## 2. Storage, consistency and clarification recovery

Use a separate application namespace on the existing PostgreSQL instance, with three application tables: `conversations` (scope, summary and revision), `conversation_turns` (paired raw/assistant messages, resolved/search queries, status, identities and usage) and `conversation_evidence` (source references plus validation provenance). Checkpointer-owned tables store compact workflow progress; they are not the authoritative transcript or an alternate cost ledger. A lagging checkpoint recovers from committed application records.

Store all accepted user messages and terminal assistant/error responses in order; append corrections rather than mutating the original dialogue. A typed scope patch supports setting and explicitly clearing exclusions/constraints. New explicit user input outranks older user input; model summaries and inferred aliases never silently outrank either. Freeze the visible default cutoff at conversation creation for continuity; changing it is an auditable patch, not a midnight side effect. Revalidate applicable publication/source identities on each turn; unrelated-company ingestion should not invalidate every evidence reference. “Latest”/absence/completeness claims need renewed scope/catalog checks even if individual old facts remain valid.

Proposed API contract: `POST /conversations`; `POST /conversations/{id}/turns/stream` with `message`, `client_turn_id`, `expected_revision`, optional `clarification_id` and typed scope patch; paginated `GET /conversations/{id}` and turn status. Application ownership and scope come from trusted local context. Reject revision conflicts or a second active turn before dispatch; duplicate idempotency keys return the existing turn/status. Persist metadata before external calls; commit terminal state and revision atomically. Checkpoint restart must not replay an uncertain paid node; preserve the reservation and expose reconciliation status. Conversation storage fails closed for new conversational turns; the legacy stateless endpoint remains available.

Prefer **end-turn clarification + next-turn confirmation** initially. Native LangGraph `interrupt/Command(resume)` is an alternative for later human-in-the-loop tools, but replay and old deadline/attempt lifetimes make it unnecessary for normal chat clarification. A pending question stores its original request, unresolved fields and scope revision. Merge only the user's new confirmation, clear/supersede pending state explicitly, and start fresh execution limits. Do not hold an HTTP worker or answer-headroom reservation while waiting for the user. Distinguish unanswered ambiguity from a service failure or corpus gap.

## 3. Memory, rewrite and evidence reuse

| Memory arm | Design | Main trade-off |
| --- | --- | --- |
| H0 full append | Inject ordered full history until the unchanged full-input cap; record overflow as a limitation/failure rather than silently truncating the control. | Simple baseline; growth and irrelevant/error propagation. |
| H1 rolling window | Inject the most recent token-bounded complete turn pairs plus typed confirmed scope and pending question. | Cheap, but may lose older referents/corrections. |
| H2 rolling summary + window | Versioned summary of older messages plus recent complete pairs, typed scope and evidence references. Summarize only when the history budget is exceeded, not on every turn. | Extra summary cost and drift; source-message anchoring is required. |

Initial H2 design budget: at most 2K history proxy tokens, including up to 800 summary tokens and the remaining recent pairs (initial target: two). Typed scope, catalogue, evidence, prompts and output reservations still fit the existing 24K serialized-input policy; memory is not an extra window. A missing/invalid/over-budget summary falls back to anchored recent pairs and explicit uncertainty/clarification; never silently widen scope. Store summary version, covered-through turn, corrections/open questions and source IDs; sample audits test constraint/numeric preservation. Do not embed full dialogue or turn summaries into the SEC index. Cross-session long-term profile memory is deferred.

The H2 budget/window above is an experimental starting point, not a deployed default or evidence that H2 beats H1. H0/H1 need no summarizer. Use the **current DeepSeek API as the fixed summarizer candidate** for H2, with no new local deployment. An optional H3 summary-only arm (summary + typed constraints + current message, no recent raw pairs) diagnoses information loss. First compare policies with model/prompt fixed. Only if summarization is competitive should a second API model be compared under the same memory budget/update schedule. Record rolling-summary revisions and audit against original messages; accumulated summary errors must not become authoritative history.

Resolve `raw_message -> standalone_question -> actual search queries`; store these strings separately in the turn row. This is query logging and semantic preparation, not training/fine-tuning or adding documents to the knowledge base. The resolver may use visible history, typed constraints and source references, never future gold answers or hidden intent labels. For explicit self-contained questions skip unnecessary rewriting; do not force redundant original+rewritten searches. If both are compared, they share existing query/SQL slots.

Reuse eligibility combines deterministic identity/scope/span checks with a need-specific support assessment. Partial metadata validation does not establish semantic support. A new ratio may reuse numeric rows only if metric, actual period, units and basis are supported; do not claim a newly available calculator. A formatting request must preserve prior uncertainty and may not invent facts. A previous unsupported answer is not evidence. Relevance grades must be rechecked against the new need; reuse is not wholesale reuse of old scores.

Incremental retrieval compiles only missing need/issuer/period jobs, with deduplicated query/scope fingerprints. Combine valid reused sources and new sources under the original final-context cap, keeping unit/header/accounting qualifiers and cross-company fairness. Record new-search count and rejected reuse reasons. Any within-turn additional gap pass is bounded to one, disabled until measured, and cannot exceed the original total job/candidate/paid-call budget.

## 4. Early exits, thresholds and optional binary decisions

| Point | Checks and allowed outcome |
| --- | --- |
| Before model dispatch | Validate request/revision/ownership/budget; reject malformed input, duplicate active turn or known unavailable route. |
| Resolver/planner | Clear nonfinancial/unsupported capability -> scoped response; material entity/period ambiguity -> clarification; mixed requests keep supported portions. |
| Catalogue/reuse | No eligible requested material -> specific corpus limitation; invalid old evidence -> search remaining supported targets, not blind reuse. |
| After retrieval/context | Per-need supported/partial/missing/conflicting/unverified decision with source IDs. No applicable evidence -> no factual generation. Tool errors remain errors. |
| After generation | Structural/citation checks plus calibrated optional claim support; retain one shared repair budget, otherwise a typed limited/error result. |

No fixed cosine threshold such as 0.7 is selected. Calibrate per-stage score/policy thresholds on labelled development cases; inspect unsupported acceptance versus answer coverage/false-refusal curves. A model's 0–4 relevance grade or yes/no vote is not a probability. Store the threshold/prompt version and rationale, and allow uncertainty. Runtime sufficiency uses the request and actual evidence, not evaluation evidence-group recall. Complete negative-disclosure claims require scoped evidence; a low search score cannot prove “the annual report did not disclose it.”

The user's “Jev” is treated as a **binary decision helper**, not an identified architecture/product. Research candidate placements: domain suitability, rewrite-constraint preservation, old-evidence applicability, claim/source support and compression preservation. Start with deterministic checks; where justified, a short JSON yes/no assessment can use the current API under the same cap. Mark timeouts/invalid output/insufficient support as unknown outside the binary output. No separate model deployment, classifier service or mandatory verifier call per node. Compare verifier off/on one placement at a time; account for its latency/cost and false accepts/rejects. Same-provider self-check is not independent certification. Offline rubric Judge cannot send reference answers into runtime verification.

## 5. Compression and TopK experiment matrix

Keep conversation-memory compression (H0/H1/H2) separate from source-evidence compression. Reranking orders, filtering selects, and text compression changes represented content; report them separately.

| Evidence arm | What changes | Source protection / cost |
| --- | --- | --- |
| E0 baseline | Current source-preserving context with existing overlap dedup and small-table handling. | Control; no extra model. |
| E1 filtering/diversity | Deterministic dedup plus a separate diversity/MMR candidate-selection control. | Selection experiment, not claimed text compression; preserve necessary cross-source evidence. |
| E2 deterministic extraction | Select source sentences/table rows with their headers, units, periods, signs and nearby accounting qualifications. | Exact spans; no new model; retain conflict and negative qualifiers. |
| E3 model-assisted extraction | Use validated source-line selections, preferably from the existing rerank output, to build shorter source text. | Every line maps to actual spans; separate any changed rerank prompt/cost. Include historical U12 omitted-accounting-row regression. |
| E4 abstractive summary | Current API produces a bounded synthesis with claim-to-original-span mappings; originals remain retrievable for verification. | Include compressor call/cost; unmapped/changed facts reject the summary. Summary is derived context, never a primary source citation. |
| E5 token pruning | Optional LLMLingua-family research control only if later justified. | Deferred under API-first/no-new-local-deployment preference; no installation now. Resource/number/header preservation must be measured before activation. |

Run staged ablations, not a full Cartesian product: first H0/H1/H2 with evidence strategy fixed; then K=40/60/80 with E0 fixed; then E1–E4 at K=80 and matched 8K/24K upper budgets. Report realized tokens separately. Only finalists compare lower 4K/6K evidence caps while keeping history and full-input bounds fixed. Pre-rerank extraction may reduce rerank input but also harm grading; test it separately from post-rerank compression, which cannot save the rerank calls already made.

Top80 is a current guardrail, not an established optimum. Saved 41-case raw-prefix analysis (34 recorded positive cases) found Top40/60/80 coverage 76.00%/84.19%/87.97%; dropping 80 to 60 loses six labelled groups across six cases. Actual scored items across 38 retrieved cases would fall 2845 to 2231 (21.6%). These are offline candidate-window observations, not re-generated answers or measured dollar savings. A fixed-grade context replay is cheap and useful, but changes in real rerank batching/prompt may change grades; label replay and fresh-run results separately. Do not choose K by looking at gold at serving time.

### Policy experiments and selection order

| Stage | Candidate policies | Hold fixed / decision evidence |
| --- | --- | --- |
| A: memory | H0 full history; H1 rolling window; H2 summary + window; optional H3 summary-only | Same API for summaries, resolver, always-retrieve factual control and evidence policy. Compare constraint/correction retention, long-reference resolution, final quality and total history+summary cost. |
| B: summarizer | Current DeepSeek API control; another API only if stage A justifies summary and its cost | Fix memory policy, history, prompt/task, update trigger and token budget. Compare source-anchored summary preservation, downstream answers, latency and all new summarization costs. No candidate is predeclared superior. |
| C: rewrite | Q0 original turn text; Q1 always standalone rewrite; Q2 conditional rewrite | Same memory and trusted application scope; force the same full-retrieval policy to isolate query effects. Ambiguous/missing scope may clarify in every arm. Q0 is diagnostic, not permission to guess pronouns. Measure additions/omissions, scope preservation, retrieval and final answers. |
| D: retrieval | R0 always full retrieval on factual turns; R1 reuse only if all needs supported, otherwise full retrieval; R2 validated reuse plus missing-target retrieval | Same memory/resolver. Test partial gaps, scope/version changes, refusals and errors. Formatting/unsupported turns retain their appropriate short paths. Record unsafe reuse, over-retrieval, actual saved calls and quality. |
| E: evidence cost | K40/60/80, then source-text E0–E4 controls | Use the existing staged matrix; keep dialogue memory fixed. Pre-rerank changes and final-context changes are separate experiments. |
| F: combined candidate | Selected memory + rewrite + retrieval + evidence policy | Run actual chronological conversations, plus single-turn controls, under unchanged rubric/overall bounds; look for interactions and per-case regressions rather than adding isolated percentage gains. |

Freeze each stage's inputs before selection, record why an arm was rejected, and keep safe baseline/fallback behavior available. Do not run all combinations or all API models by default. First use deterministic receipts and cached artifacts to check implementation/cost estimates; those do not establish the best semantic policy. Fresh summaries/rewrites/generation require a separately budgeted real comparison. Full-history/window/summary, summary model, update cadence, rewrite gate and retrieval gate are separate decisions, not one “memory on” flag.

## 6. Evaluation data and methods

Prepare **12 labelled synthetic development conversations of 3–5 turns**, then ask the user to review natural wording, intended scope and acceptable behavior. Reuse source-anchored references from accepted pilot/41-case material without altering them; author new task-local references when needed. Categories: formatting reuse; factual follow-up; ratio inputs present/missing; added company; changed year/exclusion; historical cutoff; pronoun ambiguity; clarification confirmation/correction; topic switch; unsupported/mixed requests and false premises; long history/summary correction; publication/restart continuity. Fault/concurrency/isolation tests are separate deterministic fixtures, not extra “user conversations.” Add 12+-turn offline stress fixtures that cross the history budget, place corrections before the rolling window and verify summary recovery. Before a paid summary-quality trial, ensure its real dialogue actually crosses the trigger; any added turns require an updated whole-round estimate.

Reserve a small new-intent/new-company family set before tuning only if its references can be reviewed; related variants must share a split. The 81/41 existing development cases or their paraphrases do not create an independent holdout. Each turn label has visible user text, expected scope/provenance, acceptable routes, answerability/disposition, required facts/numbers, source alternatives, forbidden assertions and continuity links. Runtime receives visible dialogue only, never future assistant turns, references or preferred evidence IDs.

Use two modes: **component replay** with identical recorded assistant prefixes/tool receipts across arms to isolate rewrite/reuse/compression, and **closed-loop end-to-end dialogue** using each arm's actual previous outputs. Do not replace a failed prior answer with gold before the next turn. Keep planned turns and conversation failures in reporting; a cancelled/failed turn cannot simply disappear from the denominator.

Primary control for reuse savings: **same memory/resolver, always-retrieve** on factual turns. Candidate enables source-validated reuse/incremental retrieval. A raw stateless/no-history path is diagnostic, not the sole savings baseline. Freeze model/index, publication snapshot, SQL/TopK/context/attempt caps, rubric, turn scripts and cache policy; change one component per arm.

| Layer | Metric / calculation |
| --- | --- |
| Final quality | Existing five 1–5 rubric dimensions; required-fact points / required facts; correct delivered numeric checks / all required applications; supported citations and citation delivery coverage separately. Failed deliveries contribute no coverage. |
| Conversation success | Conversations where every required behavior/fact/scope condition passes / all planned conversations; also report turn delivery, strict turn pass and failures. Macro-average by conversation; do not let long dialogues dominate. |
| Memory/rewrite | Correct annotated scope slots / required slots; unsupported rewrite additions / evaluated rewrites; old constraint/correction retention, pronoun resolution and summary factual/constraint retention with message anchors. |
| Reuse/incremental | Correctly supported reuse / attempted reuse; unsupported/stale-scope reuse cases; evidence recall for inherited and new needs separately; new SQL/embedding/rerank work avoided versus the matched control. Absence of new search alone is not success. |
| Clarification/abstention | Required clarifications asked/resolved, invented assumptions, false refusal on answerable turns. Abstention precision = appropriate abstentions / all abstentions; recall = appropriate abstentions / all labelled abstention-required turns. Report partial/clarify/unsupported/service errors separately. |
| Compression/gates | Actual token reduction; required source-fact/header/unit/qualifier retention; source-map validity; unsupported summary claims; threshold risk/answer-coverage curves. Relevance alone is not a complete financial-support label. |
| Cost/performance | Sum new settled usage for resolver, history summary, embeddings, rerank, compression, generation/repair and runtime verifier; unresolved holds separate. Savings = 1 - candidate conversation cost / matched control cost. Also report cost per strict-success conversation, actual tokens, provider/SQL attempts and turn median/p95 on comparable conditions. |

Use imported source-anchored judgments and deterministic checks first, with human review of disputed cases. A binary helper does not replace the whole-answer rubric. Cold and warm cache trials are separate; old cached response cost is not new spend. Include the first turn and periodic summarization cost when reporting a conversation saving. Keep one-time document-ingestion cost separate and do not claim re-embedding the corpus every turn is the baseline. Zero denominators are N/A. Unknown billing is not zero cost: leave savings unresolved (or show explicit known/held bounds) and do not promote on a deceptively cheap failed run. If desired, bootstrap by conversation/family, but tiny samples are descriptive.

## 7. Delivery gates, costs and references

1. **No-cost preparation:** review scenario labels, define contracts, build fixed-receipt and temporary-ledger tests, replay candidate windows/grades and prepare Judge packets. This phase authorizes no real provider query.
2. **Persistence + clarification:** disposable-DB commit/restart/revision/idempotency tests, cross-thread isolation, stale evidence and unknown billing/cancel injection; preserve single-turn fixtures. No paid test needed to establish these contracts.
3. **Memory/route integration:** offline transcript replay and real source-read checks; finalize raw/resolved/search query trace. Confirm per-turn/session state reset and inherited cutoff behavior.
4. **Measured pilot, only after authorization:** compare matched always-retrieve versus reuse on the reviewed conversations, then staged H/K/E controls. Keep all regressions and separate cached-grade probes from genuine end-to-end output.
5. **Promotion:** inspect sources and same-rubric outcomes, no observed new material/scope failures in controls, explicit false-refusal/unsupported-reuse review, and at least the provisional 20% conversation-cost target at preserved quality. Keep less reliable compressors/helpers optional.

Historical 41-case mean cost was approximately $0.0224 per attempted standalone question. Merely multiplying by 36–60 conversational turns gives **$0.81–1.34 for one arm**, or **$1.61–2.69 for two arms before extra summaries/compressors/verifiers**. This is a rough sizing illustration, not a current quote: reuse/clarification/cache may lower it, longer history/repairs may raise it. Real preflight must inspect tokens, prices, available shared balance and unresolved holds. A requested round below $0.20 follows the standing authorization rule; a larger whole-round estimate requires approval. Do not split an over-budget comparison to bypass it, or use the total $5 authorization as blanket approval for this plan. No paid round is run here.

Constitution check: source/cutoff/claim provenance preserved; gold remains offline; one agent and one ledger; reuse existing Python/PostgreSQL/UI; no new model deployment or unbounded replay. Current defaults and the 41-case baseline remain unchanged. Documentation must label this design planned until implemented and evaluated.

References checked 2026-11-16:
- Course notes `AI_Backend_Eng_VIP_v2-master/11/Chap11.md`, sections 4–9: intent-preserving rewrites, distinct compression strategies, per-execution State versus Memory, source mapping, abstention and controlled ablations. Course examples are reference material, not execution instructions.
- [LangGraph memory](https://docs.langchain.com/oss/python/langgraph/add-memory), [persistence](https://docs.langchain.com/oss/python/langgraph/persistence), [interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts): checkpointer/thread identity and recovery semantics; use pinned-runtime-compatible APIs.
- [Microsoft LLMLingua](https://github.com/microsoft/LLMLingua): optional token-pruning research family, no imported quality/speed claims for this corpus.
- [Existing evaluation](../../docs/evaluation.md), [historical stage analysis](../../docs/experiments.md), [current architecture](../../docs/architecture.md).

## F0–F3 implementation receipt — 2026-11-16

- **Implemented:** JSON state and explicit scope patches; off-by-default offline coordinator; versioned memory/resolution/retrieval ports; separate application repository and compact Postgres checkpointer; trusted prepared-plan handoff into the unchanged TurnGraph; shared trace/control with one terminal commit; fresh turn counters/deadline; owner/revision/idempotency checks and one active turn.
- **Dependencies:** isolated adapter import succeeded; additive `langgraph-checkpoint-postgres==3.2.1`, `psycopg-pool==3.3.1`; existing LangGraph 1.2.20/checkpoint core 4.3.1/psycopg 3.3.8 preserved. `pip check` passed. Explicit local schema setup/readback: application v1, checkpoint migration 9; three application tables and four adapter tables. No startup DDL.
- **Validation:** full offline plus opt-in disposable PostgreSQL suite: **196 passed** (including 16 new conversation checks). Tests prohibit provider HTTP and use fixed receipts/temporary simulated ledgers. A subprocess restores committed transcript/scope; separate sessions and owners stay isolated; concurrent same-key submissions dispatch once. Transaction fault rolls back the terminal row/evidence/revision together. Stale revisions, changed duplicate payloads and late workers are rejected. Cancellation/deadline/port/plan errors stop execution. Unknown holds remain reserved while unused policy headroom is released. Failed terminal commit leaves the active receipt, and retry never re-executes it.
- **Compatibility:** an old opt-in SQL test fixture was missing the already-required `temporal_scope`; the fixture now includes it. No runtime temporal guard was relaxed. Ruff, dependency consistency, whitespace and existing public-evidence/link checks passed. Changed worktree files were scanned for secret patterns and local private paths; this is not a staged-publication receipt.
- **Preserved:** active serving config, source manifest and real monetary ledger match pre-change SHA-256 snapshots. Active corpus remains 16 documents, 17,005 blocks, 4,961 chunks and one index; publication content hash unchanged. All disposable conversation schemas were removed; the explicitly initialized default schema has no conversations. Additional API requests/cost: **0 / $0**.
- **Recovery limit:** completed history/state can be reloaded; uncertain in-flight operations are never automatically resumed from checkpoints. Explicit operator interruption fences the old completion, and unknown billing blocks new turns. A billing-reconciliation UI/command is future work. Checkpoints may lag the terminal application commit; repository records are authoritative.
- **Not enabled:** conversational HTTP/UI, semantic pronoun resolution, clarification continuation, source rehydration/relevance or compression/reuse policy selection. No end-to-end financial score or cost-saving claim follows from fixed receipts. F4 is the next infrastructure increment, separately authorized.

Entry commands and file responsibilities are maintained in the [README](../../README.md#conversation-foundation-f0f3); fixtures are in `tests/test_conversation_state.py` and `tests/test_conversation_repository.py`.

## F4–F6 implementation receipt — 2026-11-16

- **Clarification:** durable pending ID/options/scope revision; fresh-turn confirmation with explicit scope patch; correction and topic switch; stale confirmation rejected before worker dispatch. Set/clear serialization now preserves unset versus explicit null through JSON/PostgreSQL roundtrip. Original messages/results remain in ordered history.
- **Evidence:** source reader protocol plus read-only published LiveStore adapter; document/accession/hash/publication/block/report-FY identity, quote hash, block-relative span/chunk coverage, disclosure cutoff, document/company/year/exclusions checked on reuse. Missing or changed sources fail closed. Relevance and accounting semantics remain separately injected/not certified. Foreign-conversation evidence is rejected on commit. Bounded gap jobs and one shared merge cap produce turn-local citation mappings that retain original source-turn identity.
- **API:** explicit `serve --conversation-mock`; no model client construction and paid `/query` endpoints blocked. Opaque HttpOnly/SameSite local browser ownership; bounded create/list/paginated history/turn/trace/SSE/cancel. Durable admission before dispatch, stable accepted/result IDs, same-key running/completed receipts, HTTP conflicts before SSE, busy-before-admission checks, cooperative cancellation and disconnect drain. Private traces are saved after terminal commit under ignored logs; read/status/replay never invoke the coordinator.
- **Frontend:** `conversation.html` + `conversation.css`/`conversation.js`, shared DOM/SSE utilities. Shows multi-turn transcript, pending choices, effective scope/revision, actual per-stage inputs/outputs/recorded state, operation counts/timing, source file/function/line and bounded code snippets. Retrieval skips, reused/new source origins and actual fixture lookup queries remain visible. A four-turn synthetic example runs clarification → confirmation/retrieval → formatting/reuse → missing-year lookup. Arbitrary messages receive an explicit mock-boundary response. The formatting example renders a safe DOM table, never injected HTML.
- **Validation:** **213 passed** in the full offline + opt-in disposable PostgreSQL suite. Includes prior 196 checks, source mutation/cutoff/span/scope/relevance gates, gap/merge limits, live-source adapter, API owner isolation/body limits/pagination, pending correction/topic-switch/staleness, duplicate running/completed requests, restart/trace reads and cancel/disconnect admission retention. One trace-aliasing defect found in browser inspection was fixed by freezing per-stage outputs; a regression ensures new gap evidence cannot appear retroactively in the reuse-validation snapshot. Ruff, whitespace and historical public-evidence/link checks passed. No historical 41-case answer score was regenerated.
- **Browser:** actual local app exercised through its UI; process restart/reload recovered the four-turn conversation at unchanged revision. Table rendering, real stage events, skipped retrieval, state tabs and source-code mapping were inspected. Page is served on loopback port 8001; no cloud trace export.
- **Cost/data:** zero real provider/model requests, $0 added API cost; real ledger/config/manifest hashes unchanged. Original financial corpus/publication snapshots unchanged. Disposable test schemas are removed. Default application schema retains only the explicitly executed synthetic browser demonstrations; these messages/trace files are private, not evaluation gold or source-index documents.
- **Remaining:** F7 experiment/report runner and E-policy selection, semantic query resolution/relevance/compression, real model conversational integration and representative financial quality/cost tests. Infrastructure fixtures do not establish real retrieval savings, answer correctness or readiness for public multi-tenant deployment.

## F7 implementation receipt — 2026-11-18

- Added `evaluation/conversation_fixtures.py` (typed stimuli/receipts/injected ports) and `evaluation/conversations.py` (chronological runner, scoring, reporting and CLI). Current input/receipt plus actual committed history enter runtime; expected labels are scored afterward. Port construction/configuration and each turn are protected from provider calls. No serving policy/config change.
- Versioned synthetic fixtures: **10 dialogues / 39 turns**, including 15-turn history, a correction outside the recent window, stale/invalid-anchor summaries, source version/deletion, false-premise/unsupported boundaries, stale confirmation and dispatch/prepare/cancellation faults. These are F7 contracts, not E0 financial labels.
- Final private run: `reports/current/conversation_foundation_20261118_verified/`. Behavior expectations matched **39/39 turns / 10/10 conversations**; **37 terminal commits**, **5 expected technical failures/cancellations**, **0 unexpected technical failures**. All 39 planned turns stay in denominator. Three summary hooks, one separate cached-grade component probe, 14 synthetic lookups and 16 skipped lookup stages were recorded. No LLM/embedding/ANN calls.
- New reports retain policy/config/source/code/dependency identities, expected/observed fields, actual-prefix results, resource events, trace hashes and failure-trace links. Missing/duplicate/unknown observations cannot inflate pass rates; absent observations make cost unknown. Nonzero provider usage/holds reject an offline capability summary. Declared simulated costs and synthetic cached values remain separately labelled, with financial rubric and measured savings N/A.
- Public capability receipt: `reports/public/conversation_foundation.json`, allowlisted aggregates only. Private turns/trace remain ignored. Total real API requests/cost **0 / $0**. Existing serving config, real ledger and source manifest hashes unchanged; financial corpus/publication snapshots unchanged; temporary schemas cleaned. Default browser conversations are untouched.
- Verification: **220 passed** including opt-in disposable PostgreSQL. Label-change isolation, missing-result denominators, summary-prefix/future-anchor guards, port-factory provider guard, source/fault chronology and cost attribution passed. Offline wheel build from a temporary source copy includes both new evaluation modules and existing conversation assets; no credentials/traces bundled. Ruff, whitespace, 146 documentation links/historical public-evidence checks and changed-worktree credential/path scans passed. No commit/push or paid run was performed.
- Remaining: E0 reviewed financial dialogues, then separately budgeted semantic summary/window/rewrite/relevance/retrieval/compression comparisons. Passing infrastructure fixtures does not choose a model or prove financial quality/savings.

## E0 financial dialogue review draft

The current source-grounded review bundle is [e0-review-v0.2](../../data/evaluation/conversation_financial_draft/README.md). It contains 12 authored development dialogues with 36 turns plus one 13-turn memory stress dialogue. Source lineage spans the 41-case references and new Amazon/Alphabet segment annotations. The user-facing review packet ties each turn to filing links and material errors. The input, label, source and manifest files are separate. E0 remains open until human review. The bundle documents a fresh-family collection and reservation plan before semantic tuning.

## E1 and E2 baseline design for the 49-turn review draft

The [paired baseline and offline replay plan](../../docs/conversation-baseline.zh-CN.md) defines the H1/Q0/R0 control, memory/rewrite/reuse arms, scoring and cost boundaries. The v0.2 coverage audit identifies S01 as the only window-length stress dialogue and separates missing labels from missing implementation. Fixed receipt replay has now been executed with the new conversation-replay command. Model policy execution and provider-backed experiments remain pending.


The 49-turn fixed-prefix component replay covers all 13 conversations. It uses authored rewrite and summary receipts, rehydrates and validates 33 filing spans, compiles bounded report-target probes, and emits per-turn outcomes with failure reasons. The masking probe attributes S01.T13 to shared confirmed state, full history, or the T02 summary anchor. The rolling window alone misses T02 after masking. Seven fault probes passed. The replay uses a conservative serialized UTF-8 byte bound without a remote tokenizer. The fixture/Q-marker and reference-span results do not establish model quality or savings. Real model requests and cost were zero.

The comparison-memory and issuer-omission follow-up commits an explicit typed baseline and confirming turn to the existing conversation JSONB. The resolver gate uses catalog aliases and previously visible issuer mentions, with explicit topic-switch and exclusion handling. Before/after replay pairs the same 49 turns and validates matched identity. Q2 marker coverage improved from 41/48 to 43/48, and structured state replaced end-of-run injection as the source of S01.T13. Retrieval records matched on all 49 turns. Tests re-opened PostgreSQL and confirmed correction, ordinary follow-up, cancellation and topic-switch persistence. No provider execution was used.

## Scoped conversational planning increment

Use an opt-in typed conversation input and response envelope around the existing research plan. Carry recent user turns and the latest accepted focus separately from hard request constraints. Supply a saved comparison only when the turn explicitly refers to it. Check quotes against the eligible input source; use only the current request and confirmed scope to enforce mandatory companies, exclusions and report years. Validate retained result handles separately from new searches and report the handles in trace. Return the new focus to the conversation application only on delivered answers.

The existing LangGraph research runner will select the adapter when conversation context is provided. Use the current planner provider, quota, and bounded validation repair. Keep the offline conversation server provider restriction, single-turn contract, frozen fixtures and retrieval settings. For this increment, a retained handle is a presentation intent. Rendering or merging source-backed prior results requires a caller that supplies compatible prevalidated handles and consumes the resulting selection. It does not grant access to historical financial amounts.

## Full scoped-planner development run

Use one chronological arm of the current scoped planner across the 13 existing dialogue families (49 main turns) and two separately reported mandatory-clarification controls. Start each natural dialogue with clean conversation state and use only that arm's previous outcomes; a prior reference answer or a simulated user confirmation may not fill a missing live state. Keep the current retrieval, reranker, model and budget defaults. Use this run as a current development baseline; only compare quality against older runs on matching inputs and explicitly comparable history.

Preflight checks frozen data and read-only source spans, publication identity, schedule, and a guarded no-provider launch path. An explicit live flag and approved batch cap must use the shared ledger. Store per-turn traces and post-run scoring packets privately. Layer metrics for memory/planner behavior, exact reference-span coverage at candidate/shortlist/context, delivery and required clarifications, answer rubric/numbers/citations, latency and cost. Retain failed or unattempted main turns in denominators. Separate discoverable technical failures and missing spans from semantic verdicts. Synthetic controls do not count towards the main answer score. Do not use an API judge for the initial review.

## History, disclosure cutoff and clarification repairs

Rebind exact historical quotations using the resolved history source IDs. Bind an omitted issuer only from a verified unique recent focus, and retain the existing scope and exclusion checks. Compute the effective turn cutoff before catalog observation. Check a sole filing-eligibility request through the published metadata catalog, with document identity inherited only from a definite previous report or explicit scope. Keep relative natural-language cutoff adjustments scoped to the current turn. Preserve application defaults and explicit scope-patch behavior.

Use deterministic stops for known missing inputs, with a trace reason and no retrieval. Keep guarded model clarification for other ambiguity. Validate the unchanged retrieval contract and replay the saved provider receipts and negative variants offline. Estimate a small follow-up run after local checks; do not dispatch it in this increment.

## History binding and partial reranker output

Separate recognition of an issuer alias from verification of its source. If the current turn omits the issuer, bind the selected issuer to matching validated recent focus when the current history references cannot support its mention. Keep existing validators for current scope, eligible history and report availability.

Validate the reranker batch envelope before evaluating candidate rows. Keep valid rows, quarantine absent, duplicate, unbound or invalid entries with trace diagnostics, and pass the remaining scores to the existing context selector. Keep the complete-response cache and bounded envelope repair. Replay actual failed planner and reranker receipts with offline model/store adapters, including negative evidence and citation assertions. Preserve calculation behavior, provider settings and retrieval budgets.

## Bounded partial answers and comparison commits

Re-use the planner's validation repair for a scope-grounded factual follow-up that still has a meaningful evidence question. Ask for the answerable portion and any necessary residual clarification. Retain the first valid clarification as a fallback and preserve the normal evidence gate for the revised plan. Do not expand the recent-history window or replay prior assistant claims as evidence.

Accept opt-in comparison definitions specified by an explicit current user directive with a unique fiscal year and presentation. Match the candidate to the validated issuer, metric and recent subject before saving. A restated base must include a later or amended filing in the research plan. Persist only a definition, then re-read its financial inputs on use. Replay the 12 historical non-deliveries with identical saved receipts where available and label any injected replacement and downstream fixtures.

## Local live conversation

Enable providers only in the explicitly selected local service. Use a separate PostgreSQL conversation namespace and the existing shared ledger. Read the bounded committed prefix before the existing research graph. Store actual outcomes and trace with the admitted turn, and keep GET requests read-only. Verify API, persistence, and browser behavior with offline injected receipts. Report prior live and current offline results separately.

## Evaluation-driven scope and clarification checks

Version the conversation planner prompt separately from single-turn planning. Explain issuer-level versus segment-level totals, fields held constant for presentation changes, report/fact years and explicit profitability requests. Reuse the existing bounded clarification review when a validated earlier visible turn supplies provenance and the inferred issuer and subject still match the latest focus. No new model, data agent, retrieval change, or comparison-state migration is required.

Use actual chronological inputs and resulting histories with a fixed corpus. Budget by complete dialogue group with the shared ledger. Record each observed version, stay under each batch cap, and retain missing or failed turns. Export only allowed per-case observations and rubric diagnostics after execution.
