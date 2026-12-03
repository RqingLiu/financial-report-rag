# Architecture and implementation map

The default query engine is a bounded LangGraph StateGraph (`agent/graph.py`) with request-local typed business state and dependency context. `serving/runtime.py` adapts the existing CLI/API contract. A planner is still one bounded model operation, not an autonomous subagent. PostgreSQL stores sources and retrieval indexes. Deep Agents, subagents and persistent checkpoints are not used.

For the exact node/edge definitions and how `runner.py`, `graph.py` and `nodes.py` connect to retrieval, see the [workflow code guide](repository-layout.md#langgraph节点边与模块怎么串起来).

The [next-runtime proposal](rag-agent-refactor.md) describes a typed-state, bounded LangGraph migration and its dependency/replay gates. The equivalent migration is implemented; evidence-driven follow-up remains planned.

```mermaid
flowchart TB
    subgraph Ingestion["Trusted CLI ingestion"]
        SEC["SEC HTML + filing/company metadata"] --> Preflight["SHA256 / immutable source preflight; unchanged skips embedding"]
        Preflight --> Parse["lxml: paragraphs, tables, DOM locators, character offsets"]
        Parse --> Chunk["Structure chunks: 512 proxy tokens / overlap 64; long-table preservation"]
        Chunk --> Coverage["Parsed-source coverage guard before paid embedding"]
        Coverage --> Embed["Voyage 4-lite: document role / 1024 dimensions / cache / shared billing"]
        Embed --> Publish["Atomic document publication: sources, chunks, vectors, BM25 postings/statistics"]
    end
    Publish --> PG[("PostgreSQL + pgvector")]
    User["CLI / local browser / API: question, background, confirmed scope, as_of"] --> Planner["DeepSeek QueryPlan: needs, tasks, company/report FY, retrieval queries"]
    PG --> Catalog["Published catalog + registered aliases"]
    Catalog --> Planner
    Planner --> Guard["agent/scope.py + validate_plan: alias binding, per-company FY, typed confirmation"]
    Guard --> Decision{"retrieve / clarify / insufficient"}
    Decision -->|retrieve| QueryEmb["Voyage query-role embeddings"]
    Decision -->|other| Response["Answer / clarification / missing evidence / typed error"]
    QueryEmb --> Recall["Per query × company/FY: dense Top20; default HNSW cosine"]
    PG --> Recall
    Hybrid["Optional: BM25 replaces second dense variant, same SQL budget"] --> Recall
    Recall --> Fusion["Variant RRF c=60; task/company-FY interleave; retain ≤512"]
    Fusion --> Shortlist["Top80 coarse shortlist"]
    Shortlist --> Rerank["Default: LLM source-line relevance; optional Voyage CrossEncoder"]
    Rerank --> Context["Source-span dedup + small-table expansion; ≤30 items / 8K evidence / 24K serialized input"]
    Context --> Generate["DeepSeek need-aligned answer; citation ID and output structure checks"]
    Context -.-> Calc["Opt-in pilot: evidence operands + bounded Decimal arithmetic"]
    Calc -.-> Generate
    Generate --> Response
    Response --> Trace["Local stage trace, source spans, model usage and cost ledger"]
    Trace -.-> Explorer["Same FastAPI service: actual stage SSE + safe history projection; interactive trace UI"]
    Trace -.-> Eval["Offline evaluation loads gold only after evidence selection"]
```

## Runtime choices

| Component | Current default | Implementation |
| --- | --- | --- |
| Public input contract | `question`, required `as_of`, bounded `reading_context`, typed `confirmed_context` dictionary | `agent/planner.py: Request` |
| Planner | DeepSeek `deepseek-flash`, JSON schema with specific field/type repair feedback; ≤16 needs / 4 tasks / 2 queries per task; one repair | `agent/planner.py: plan_request` |
| Scope | Catalog aliases and confirmed metadata; explicit FY associations and exclusions per company | `agent/scope.py`, `agent/planner.py: validate_plan` |
| Retrieval | HNSW cosine, ef_search=100, iterative strict order, scan cap=20,000; Top20 per job; transaction-local JIT off | `retrieval/store.py: search` |
| SQL/resource bounds | ≤12 company/report-year groups per task; ≤192 actual search attempts including retries; SQL timeout 5s/attempt; one timeout recovery slot per request, no user-cancel retry | `configs/serving.json`, `retrieval/store.py` |
| Coarse fusion | RRF c=60 plus group/task interleave, ≤512 candidates, Top80 shortlist | `retrieval/search.py: rank_records` |
| Keyword alternative | PostgreSQL BM25 postings; one lexical job replaces the second dense job | `retrieval/lexical.py`, `retrieval/store.py` |
| Reranker | LLM 0–4 grades, need IDs and source-line bounds; batches ≤32 candidates. Invalid candidate rows are isolated before context admission. | `retrieval/rerank.py`, `retrieval/selection.py` |
| Dedicated reranker | Optional `rerank-3-lite` query/document joint scoring; not embedding similarity | `providers/voyage.py: CrossEncoder` |
| Context | Original spans, overlap dedup and bounded table expansion; 8K/24K proxy-token caps | `retrieval/evidence.py`, `retrieval/context.py` |
| Answer | Supported/partial/missing per need; one structural repair with the preceding response and typed feedback; no automatic semantic acceptance | `answering/generation.py` |
| Arithmetic preparation | Opt-in (`calculation_tool=false` by default): one model call selects ≤32 source-anchored values/expressions; bounded Decimal execution, no arbitrary code. Literal/sign checks do not certify metric, period or unit selection | `answering/calculations.py`, `serving/runtime.py` |
| API | Localhost FastAPI, ≤2 in-flight requests, admission before worker dispatch | `serving/api.py` |
| Query UI | Static HTML/CSS/JS, actual stage SSE, read-only history; shared pipeline/budget | `serving/static/`, `serving/explorer.py` ([details](trace-explorer.md)) |
| Cost/trace | Persistent reservations; unknown billing stays reserved; no blind paid retry | `providers/llm.py`, `core/tracing.py` |

`cl100k_base` counts are a budget proxy, not the providers' billing tokenizer. Default retrieval is dense multi-query plus LLM reranking; retired rule-based hybrid controls have been removed from the source tree.

The optional `pipeline.compact_planner_payload` setting omits JSON Schema titles and uses compact JSON in both single-turn and conversation planning. It preserves request fields, catalog selection, history, schema constraints, and the existing planner repair limit. Its prompt version and cache keys are separate. The default uses the original encoding.

`compact_answer_payload` is an opt-in downstream layout. The answer and worksheet models receive the same answer needs, source text, citation IDs, report metadata and constraints. Retrieval jobs, source URLs and internal chunk offsets remain in serving state and traces. Context selection and worksheet result admission keep the existing envelope. The actual serialized model input is still checked against the configured cap. The generation trace records the layout version.

The optional `verified_segment_change` setting can answer an inherited two-year business amount comparison directly from a complete admitted financial table. The answer node checks the company, dates, measure, business row and source unit, then runs the Decimal worksheet. Unsupported or conflicting evidence uses the ordinary answer path.

The optional `verified_inventory_bridge` setting reconciles a signed inventory write-down table with consolidated gross-profit amounts from the same annual report. It verifies the management discussion and statement scales independently, cites the previously admitted source blocks, and renders the Decimal calculation. A demand attribution follow-up can report the unallocated remainder and cited factors.

The optional `verified_inventory_days` setting computes annual inventory days after an ending-inventory comparison. The answer node verifies dated consolidated statements, overlapping balances, comparable units and the actual length of each fiscal year. It uses Decimal and keeps the original source citations. With `presentation_reuse` enabled, an immediate annual-only follow-up can reuse those citations to explain why the annual calculation cannot identify a quarterly turning point.

With `verified_cash_flow_basis` and `presentation_reuse` enabled, a supported cash-flow comparison uses the exact annual cash-flow statement. It reconciles separately reported continuing and discontinued amounts before subtracting cash PPE purchases. An add-row request preserves the prior rows and reports a missing value when the new issuer discloses only combined PPE and intangible purchases. Explicit approval applies to one named row. The branch supports dated columns and calendar-year headers, and falls back for conflicting statements, unverified amendments, or ambiguous consent.

The optional `verified_revenue_growth` setting computes annual revenue growth for a qualified conversation follow-up. Every year-over-year pair comes from one complete admitted table, and overlapping tables must agree on the measure, basis, period ends, amounts, and unit. The answer includes the comparison base. A causal need can be omitted only for a question that asks solely about the trend.

With `presentation_reuse` and `verified_market_share_boundary` enabled, a follow-up about a proposed company-only market-share denominator can reuse the immediately preceding revenue comparison. The coordinator revalidates the source pins, report dates and financial bases before explaining the evidence boundary. It makes no market-wide estimate.

With `presentation_reuse` and `verified_pinned_business_table` enabled, the coordinator can answer a named monetary row lookup from an already cited annual table. A subsequent prior-year or difference question can use the same publication and evidence. The handler verifies the issuer, measure, dated columns, printed unit, and full source span. Temporary lookups keep separately saved comparison definitions.

With `presentation_reuse` and `verified_consolidated_followup` enabled, the coordinator can read a consolidated amount from the same pinned annual publication after an explicit scope switch. A bounded SQL query finds the titled statement if it has yet to be cited. Subsequent amount and scale requests can reuse the verified statement pin. Scale conversion preserves the source currency and remains independent of saved segment comparison bases.

The optional `rerank_verified_partial_reuse` setting revalidates finalized partial receipts for the exact question, needs, source lines, and ordered candidates. A complete cache hit takes precedence. Valid grades must be a majority and directly support all requested needs in the batch. Rejected rows remain quarantined. Partial records use a separate cache directory.

With `presentation_reuse`, `group_scope_planning`, and `verified_temporary_group_reuse` enabled, a named group operating-income follow-up can reuse the original combined segment row and its restatement note. The next same-scope annual comparison can reuse that publication and source row. Both operations leave saved comparison definitions unchanged.

The opt-in `verified_published_segment` route binds a named business to its published segment label and a single annual report. It verifies the annual columns, source units, and matching sales and operating-income rows before calculating changes. A narrower product margin question can reuse the segment table and its definition to explain the disclosure boundary. The opt-in `verified_segment_attribution` route revalidates an immediately preceding margin and makes one bounded read from that filing for the operating-income explanation, revenue explanation, and segment definition. Each disclosure has its own citation. Both routes require `presentation_reuse` and `segment_routing`; unresolved or conflicting source matches use the ordinary planner.

The opt-in `verified_customer_disclosure` route follows one issuer's previously discussed direct customers into one specified annual report. It checks the disclosed count and revenue percentages from text or a dated concentration table. The response cites the purchase-path definitions and explains the limit on identifying end users. Explicit issuer switches, indirect-customer requests, and unverified scopes use ordinary planning. This route requires `presentation_reuse`.

The 2026-11-07 reliability follow-up keeps planner, ANN parameters, fusion, reranker and context caps unchanged. The experimental generation profile emphasizes complete comparisons, late rounding, period-specific accounting-effect bridges and trend checks. Both that profile and arithmetic preparation require `calculation_tool=true`; the default generation prompt is unchanged. Structural repair and optional arithmetic remain within the shared paid-call ledger and 24K input cap. A second invalid structure remains a visible failure; a rejected arithmetic worksheet supplies no verified results. These checks do not establish answer truthfulness.

## Storage and provenance

`documents` holds immutable filing metadata; `blocks` holds parsed text/table structure and DOM/character locators; `chunks` holds source spans, embedding text, vectors and lexical fields. `publications` makes complete documents visible. `postings`, `term_stats` and index length statistics support BM25. Every selected evidence record carries document/accession context, date and source spans.

The current serving namespace is `finrag_live_ready`. The old `finrag` (five research chunk configurations) and `finrag_live` (bootstrap copy) schemas were removed on 2026-11-07. Compact historical results remain under `reports/public/`; retired vectors do not occupy a second database copy. The active schema retains one selected chunk configuration. Current ingestion publishes directly from HTML and metadata; it does not require bootstrap or the old research database.

Company aliases can be updated through the trusted metadata CLI without editing Python issuer lists. They are business entity metadata, not tenant authorization. This service has no public deployment or multi-tenant authorization claim.

## Correctness boundaries

- Report FY and a numeric table's fact FY are different. Explicit report constraints and confirmed scopes are guarded; arbitrary financial-period language still needs clarification and held-out evaluation.
- The FY guard recognizes explicit `FY2024`/ranges and bounded company associations. It is not a universal temporal parser. Unknown aliases should be clarified or registered rather than guessed.
- Long tables with four or fewer rows are retained even after preceding prose. Rows/headers can exceed the target chunk size; source coverage does not prove correct financial column interpretation.
- Citation existence, source offsets and answer shape are checked. Numeric accuracy, causal support and claim-level entailment are not automatically verified.
- A monotonic request deadline, native phase/SQL timeouts and cooperative cancellation are implemented. Already submitted synchronous calls drain; hard real-time interruption and representative load acceptance are not claimed.

The ANN filtering and iterative-scan approach follows [pgvector's documented behavior](https://github.com/pgvector/pgvector#filtering). Small filtered sets may favor exact search; no automatic router is currently enabled.


## LangGraph migration — 2026-11-08

`agent/runner.py` binds RunPolicy, then invokes the compiled graph. `agent/nodes.py` calls the existing algorithms; `reference.py` retains the sequential rollback control. Plans, ranking, evidence and answer inputs are compared with deterministic receipts; this is an orchestration check, not a new answer-quality score. Node transitions/tool receipts and additive typed outcomes are recorded alongside the original spans. No graph retry policy or checkpoint backend is enabled. Availability gating does not assert semantic sufficiency.

`configs/serving.json` keeps the same retrieval/context/model settings and adds `engine` and `run_policy`. Request-local counts and optional deadline/cost caps share the existing persistent ledger; unknown charges remain held. Deadline checks are cooperative, with existing HTTP/SQL timeouts for in-flight operations. [Detailed source and state map](repository-layout.md).


## Shared execution control — 2026-11-09

`serving/runtime.py` starts the request trace/control **before resource setup**, then `agent/runner.py` binds it throughout the graph. `agent/policy.py` owns request-wide node/model/provider/search/repair/recovery counts and monotonic time. `providers/llm.py` owns the sole persistent monetary ledger, including atomic answer headroom and optional resumed batch caps; there is no second balance.

Active policy: 180s/request, $0.15/request, $0.04 answer headroom, ≤16 nodes / 32 logical LLM calls / 64 actual provider requests / 192 search attempts. Planner/answer and each rerank batch get at most one schema repair; the whole request has one confirmed SQL-timeout recovery. Connect-only retry defaults to zero. The active cumulative shared stop is $4.90 of the user-authorized $5 total; $0.10 is retained for legacy embedding usage outside this ledger. Settled charges and unresolved reservations are preserved. This corrects the stale $1.60 default on 2026-11-12; per-request, retrieval/context/model parameters remain unchanged.

HTTP phase and search SQL timeouts are clamped to remaining time. Stream disconnect, explicit local cancellation and CLI Ctrl-C prevent subsequent actions; in-flight operations are not promised to stop instantly. Known late usage settles before delivery is suppressed; unknown charges remain held. Technical failures preserve typed outcomes and may expose **evidence-only** fallback without a generated answer. Scope insufficiency and dependency failures remain distinct. See [policy behavior and offline verification](rag-agent-refactor.md#6-orchestrator与执行策略).

## Live workflow observations — 2026-11-12

The browser reads graph-owned topology and separate node/stage events. New executions capture bounded allowlisted business state and operation-linked spans; old state omissions stay explicit. Managed local evaluation history enables baseline replay with no provider calls. This is additive observation/UI work: query planning, retrieval, reranking, generation and budgets are unchanged. [UI and module guide](trace-explorer.md).

## Analysis periods and information cutoff — 2026-11-12

`Request.as_of` limits filing availability (`filed_at <= as_of`); it does not choose the requested fact year. The browser defaults it to today under Advanced options. Explicit requested/confirmed periods survive planning; eligible later filings may support earlier facts when the user has not restricted report years.

`agent/planner.py` adds `Plan.temporal_scope`: analysis-period interpretation, scope source, exact user quote when applicable and a concise decision basis. New live responses require it; old records remain readable. Planner cache identity is `catalog-queryplan-v4-temporal-scope`. With no period and a reasonably answerable question, use each requested company's eligible catalog report years and disclose that metadata in the rendered answer. Reject omitted default coverage, fabricated scope quotes or a clarification scope routed to retrieval. Material calendar/fiscal or comparison-period ambiguity asks a concrete question and follows the existing early clarification exit. Semantic ambiguity judgments remain model-dependent and need subsequent authorized real-query evaluation.

`core/observations.py` and `serving/explorer.py` allowlist the annotation; `static/js/inspector.js` displays recorded scope plus its provenance. `answering/generation.py` prepends a deterministic metadata notice for catalog-default scope even when the model omits it. No Top-k, index, reranking strategy, answer model, budget or retry settings changed for this increment. Offline tests: `tests/test_temporal_scope.py`; spec: [temporal scope](../specs/015-temporal-scope/spec.md).

## Conversational foundation — 2026-11-16

[Spec 016](../specs/016-conversational-rag/spec.md) defines the local conversation entry. Admission in `serving/conversations.py` precedes the compact `prepare → execute_turn` graph. The live service loads at most two committed user turns and current session state before invoking the shared research graph. The repository owns the terminal commit.

PostgreSQL uses `finrag_conversations_live` for live turns and `finrag_conversations` for mock turns. Each schema contains `conversations`, `conversation_turns`, `conversation_evidence` and checkpointer-owned tables. Conversation revision/owner, original input, scope patches/provenance, result, queries, policy identities and evidence references are durable. Checkpoints contain only server IDs/revision/progress, never candidates, clients or large context. Application records own recovery: no `invoke(None)`/paid-node replay. Pending execution returns its original running receipt; explicit operator interruption fences late completion. Unknown billing requires reconciliation and preserves the original ledger hold. Each accepted new turn receives a fresh RunControl/deadline under existing caps. Mock mode prohibits provider calls. Explicit `--conversation-live` enables providers with the existing shared ledger and per-turn caps.

Setup/inspection is explicit through `conversation-db`; startup performs no DDL. The checkpointer uses a dedicated connection, isolated search path and a restricted serializer. Contracts include pending clarification and versioned memory/resolution/retrieval ports. Clarification lifecycle, source validity, bounded gap/citation ports and local conversation endpoints/UI are now implemented for offline fixtures. Actual semantic compression and routing/relevance/reuse policy selection remain strategy work; no model/threshold/TopK winner is claimed. [Entry commands and offline checks](../README.md#conversation-foundation-f0f7).

### Offline conversation entry (F4–F6)

`serve --conversation-mock` registers `serving/conversation_api.py` and serves `static/conversation.html`; `/query` and `/query/stream` are blocked in that server. Default `serve` and single-turn strategies are unchanged. Each browser has an opaque HttpOnly/SameSite owner cookie; every history/turn/trace/cancel read checks repository ownership. POST admission precedes SSE/worker dispatch. Same key/payload reuses the receipt, active conflicting turns/revisions return 409; disconnect requests cancellation while admission remains held until worker drain. Reload/replay are GETs only. Trace observations are copied before enqueue and saved privately after terminal commit; missing trace does not rerun work.

Pending clarification ID/revision is checked on admission. Confirmations start fresh turns; explicit set/clear scope patches survive JSON roundtrip without losing unset/null semantics. Replacement, correction and topic switch retain append-only history. Reused references must originate in the same conversation, then pass current source identity/hash/publication/span/cutoff/scope and separately injected relevance checks. Block-relative offsets and quote hashes are required. `conversation_evidence.py` compiles bounded gap jobs, deduplicates under one context cap and assigns turn-local citation IDs. The mock path uses synthetic source lookups; it does not call pgvector, embeddings or a reranker and does not report those as real SQL/model attempts. The published LiveStore source reader is a separately tested read-only adapter, not an enabled conversational policy.

The UI shows recorded state fields rather than reconstructing unavailable snapshots, actual stage timing/source hashes and explicit skipped retrieval. Fixture routing/formatting/answers demonstrate plumbing only. No production memory strategy, context-compression policy or model was selected.

### Offline conversation evaluation (F7, 2026-11-18)

`python -m finrag.evaluation conversations` runs typed synthetic stimuli through the existing ConversationCoordinator on disposable PostgreSQL. `evaluation/conversation_fixtures.py` supplies current-turn environment/summary/cache receipts; `evaluation/conversations.py` executes chronology, checks behavior after execution and writes reports. Future inputs/expected labels never enter ports; failed predecessors are retained as actually recorded. An outer provider guard also covers port construction/configuration; per-turn controls remain independent. Default serving/retrieval/generation are unchanged.

Reports keep every planned turn/conversation, distinguish expected fault behavior from technical delivery, and link recorded failure traces without replay. Private turns/traces stay in ignored reports/current; a fixed allowlist produces the public aggregate receipt. Missing observations do not imply zero spend; unknown holds/nonzero provider use reject an offline capability run. Simulated estimates and synthetic cached-grade values are not measured savings. These hooks do not select memory compression, rewriting, semantic relevance or a model. [Evaluation contract](evaluation.md#conversation-foundation-contracts-f7).

### Scoped conversational planner

The optional [conversation adapter](../src/finrag/agent/conversation_planning.py) sends the raw question, the latest resolved focus, two prior user turns and any eligible comparison separately. A saved comparison is supplied only when the current turn refers to the earlier agreement. Prior assistant text is excluded from the planning context. Selected history provides provenance without adding mandatory issuers, exclusions or report years.

In this mode a single call returns `intent`, `retained_result_ids` and the existing research plan. LangGraph executes the research plan. Retained results are pre-authorized presentation handles and do not add search jobs. Each handle is checked against the active filing catalog and cutoff. The caller owns evidence validation and display assembly. The resolved intent is available to generation and the next conversation turn; use current verified evidence to support financial claims. Missing saved comparisons route to clarification without retrieval.

The bounded validation repair is shared with single-turn planning. Conversation responses use a distinct prompt version/cache identity. The single-turn schema and default web API, the offline conversation UI, retrieval defaults and policy limits are preserved. The adapter's comparison reference detection covers explicit common phrasings. Broader natural-language coverage and mixed questions that combine an unresolved comparison with independent answerable tasks remain evaluation targets.

The research runner resolves explicit disclosure dates and supported relative day shifts before observing the catalog. A natural-language adjustment applies to the current turn. Conflicting or unresolved adjustments ask for a precise date. The planner rebinds a misattributed quote only when it matches a selected eligible history source. An omitted issuer can be inherited from a single validated recent focus. A question solely about a uniquely identified filing's availability compares its filing date with the effective cutoff using catalog metadata. It makes no model or retrieval call. Known missing comparison anchors return targeted clarification. A model clarification can be delivered without a fiscal-period assertion when its only validation error is a peripheral temporal annotation.

Issuer binding checks both alias identity and provenance. For a history-linked follow-up that omits the issuer, the planner can add the validated recent focus turn when it supports the selected issuer and the selected history cannot support the mention. The final plan still passes the current scope, exclusion, report-year and cutoff validators.

The shared LLM reranker records isolated row failures under `rerank.outputs.event[].candidate_issues`. Only validated grades can reach context selection. Duplicate IDs invalidate their candidate, and missing, unbound and invalid grades are logged. An empty validated context follows the graph's insufficient-evidence route. Batch envelopes that cannot be parsed and truncated outputs use the bounded repair path. Only complete validated batches enter the reusable cache.

The opt-in `rerank_budget_fallback` profile stops new rerank requests after a pre-submission monetary refusal. Validated grades and complete cache hits keep their priority. Candidates in batches that could not be purchased may enter context in their original fused order, within the same cutoff and context limits. The trace identifies these ungraded candidates separately. Answer generation still uses the same reservation and releases the answer headroom through the ordinary ledger path.

`rerank_compact_response` bounds first-attempt output by batch size and retains score, need IDs, and one-based source ranges. `rerank_compact_lines` additionally encodes the same source lines as an ordered string array. The protocols preserve batch boundaries and have distinct cache keys. Validated older cache entries remain reusable. The trace records the protocol and the actual response budget. The existing full-cap repair remains available for a truncated or invalid batch envelope.

Scoped factual follow-ups with a cited recent subject, a single issuer and overlapping fiscal periods can use the existing bounded planner repair to check an independently answerable part. Scope changes or invalid replacements preserve the first valid clarification. Formatting requests that prohibit new facts require verified prior rows. These checks do not extend the recent-history window.

With `presentation_reuse` enabled, a successfully delivered research answer can save a small presentation snapshot in turn JSON. For a supported format-only request, the conversation adapter checks the immediately preceding result, cutoff, issuer scope, filing hash, index publication signature, and source offsets. It either renders prior statements directly or spends one short model call to select statement IDs. The model cannot author rows or citations. The trace records the source turn and the new citation mapping. The formatting request stays visible in recent user history. Research focus and previously consulted reports come from the most recent substantive turn in the same two-turn window. Formatting snapshots do not extend that window. Missing or stale snapshots return a clarification. The live benchmark can exercise this profile through its `--config` option.

`group_scope_planning` covers explicit aggregate follow-ups over business names previously stated by the user. It requires one prior delivered issuer and fact year. The same-scope prior-year follow-up uses the focal annual report's comparative column, subject to the ordinary filing and cutoff checks. This route builds the existing QueryPlan without a model call. It leaves company-wide totals and ambiguous profit definitions to the ordinary planner.

With the segment catalog enabled, a delivered two-year revenue comparison can anchor a short margin follow-up to the same business and periods. If retrieved source context includes a complete fiscal table with the named segment's net sales and operating income, the answer node verifies the source spans and uses the Decimal calculator. One computed change drives both the stated direction and the displayed rates. Missing or conflicting evidence keeps the ordinary answering route.

When `segment_routing` and `presentation_reuse` are enabled together, the conversation adapter can also reuse a prior delivered segment revenue and operating-income answer for a plain year-over-year margin question. It revalidates the report publication, span, and cutoff. A unique table with both periods and both segment metrics supports a Decimal calculation before new research. The trace records the preceding turn, citation, and expressions under `segment_margin_reuse`. Requests with a new scope, an excluded or ambiguous segment, or an incomplete comparative table continue through normal planning.

The opt-in source reuse path can also read a requested consolidated monetary line from an already cited annual income statement. It requires a single unchanged issuer and FY, the source-adjacent consolidated statement title, the exact published period end, a unique row, and the stated scale and currency notation. This lookup retains a separate saved comparison definition. `consolidated_statement_reuse` exposes the source turn, fiscal scope, and line in the explorer.

With `group_scope_planning` and `presentation_reuse` enabled, an explicit restated baseline can be verified against a previously cited named segment row and its matching restatement note. The saved definition carries the issuer, metric, business group, comparative fiscal year and a server-owned source pin. The pin contains identities and offsets. A later explicit return to the saved group revalidates that pin and reads both annual amounts from the original table. The general recent-history window stays at two turns. `restated_comparison_reuse` records the scope, source turn and verified row. A changed count, different issuer or year, unavailable publication, or conflicting profit basis follows ordinary research or clarification.

With `presentation_reuse` enabled, `filing_period_metadata` handles an isolated fiscal period-end question when the known published reports agree on one issuer, report fiscal year, and end date. It filters publication eligibility by the disclosure cutoff and can attach a revalidated prior citation. The resulting turn records the actual report identity separately from any saved comparison baseline. Ambiguous dates, report selection, or compound requests follow ordinary research.

Explicit natural-language comparison setup with a unique fiscal year and presentation can produce a validated comparison definition. `comparison_memory.py` checks the requested subject, metric and candidate filing vintage. The conversation repository and chronological benchmark commit that definition with its originating turn after successful delivery. A subsequent comparison re-reads the source financial inputs under the active cutoff. The state holds the definition without the financial values.

The graph applies a narrow standalone scope check before catalog SQL, then reads the published issuer aliases, fiscal periods and disclosure dates needed by the planner. This grounds company and period selection and costs a metadata read for ordinary requests. Mixed and ambiguous requests continue to scoped planning. `PLANNER_PROMPT` defines the SEC research role and scope rules. `ANSWER_PROMPT` requires source evidence and validated citations.

`segment_routing` is an opt-in catalog setting. Ingestion derives distinct branded labels and acronyms from visible rows linked to iXBRL business-segment facts. PostgreSQL stores them in the published document's company metadata. Only uniquely attributable names with a filing available by the request cutoff can validate issuer provenance. The planner receives matching labels and source document IDs when the question or relevant history names those labels. The retrieval plan still carries the requested business and fiscal scope. Generic labels such as “International” continue to need an issuer. Backfill existing publications with `python -m finrag.serving.cli segment-metadata --document-id DOCUMENT_ID --html PATH`. The command validates the raw file's published checksum and updates metadata without embedding or replacing the index.


## Conversation scope follow-up — 2026-11-29

The conversation-only planner prompt has its own cache identity, `conversation-plan-v5-scope`. It separates company-level and segment-level totals, keeps the prior quantity's scope for presentation-only changes, and allows eligible comparative columns for earlier fact years. A scope-consistent initial clarification may enter the existing one-repair path if its provenance is an older visible user turn. The single-turn schema, model, top-k, candidate and context limits stay the same. [Live evaluation and remaining scope errors](conversation-results.zh-CN.md).
