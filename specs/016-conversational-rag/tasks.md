# Foundation and strategy work tracks

**Status: F0–F7 implemented offline, 2026-11-18.** State/persistence, API/UI and the chronological fixture runner are validated. E0–E4 semantic data/policy experiments remain planned. No real model/API calls or paid runs were performed.

## Completed design
- [x] Read course chapter and current state/runner/planner/API/control/evaluation contracts.
- [x] Define conversation versus turn state, PostgreSQL persistence, evidence/source boundaries and fresh-turn clarification.
- [x] Separate architecture contracts from H/Q/R/TopK/compression/model choices; no winner selected.
- [x] Define independent foundation (F) and strategy/evaluation (E) tracks with dependencies and acceptance gates in [plan.md](plan.md).
- [x] User approved F0–F3, then F4–F6 with offline mock validation and a running page; F7 was authorized and completed offline on 2026-11-18. Financial dialogue review belongs to E0.

## F: foundation and infrastructure
- [x] F0.1 Capture single-turn/config/ledger/corpus identity and current offline regressions; preserve existing endpoints/defaults.
- [x] F0.2 Define disabled-by-default conversation entry and dependency injection that lets tests forbid provider HTTP calls; check adapter compatibility without automatic environment replacement.
- [x] F1.1 Define serializable Conversation/Turn/PendingClarification/EvidenceRef contracts; keep resource handles out of persisted state.
- [x] F1.2 Define MemoryView/Resolution/RetrievalDecision interfaces with policy/version/source IDs and errors; separate raw/resolved/search strings and explicit scope patches.
- [x] F2.1 Pin and verify PostgreSQL checkpointer compatibility in an isolated environment after implementation starts; maintain runtime/evaluation locks consistently.
- [x] F2.2 Add explicit versioned setup/dry-run/readback for the three application tables and compact checkpoints; use existing PostgreSQL, no new service or automatic web-startup DDL.
- [x] F2.3 Test disposable persistence: ordered transcript, atomic terminal commit, revision, pagination, restart and conversation isolation; leave filing/index/publication tables unchanged.
- [x] F3.1 Add compact ConversationGraph shell around the current ephemeral TurnGraph with one shared trace/control and trusted prepared-plan handoff.
- [x] F3.2 Refactor lifecycle handoff as needed; test fresh counters/deadline, single terminal finalization, budget/answer holds and cancellation under the unchanged node/call limits.
- [x] F3.3 Implement idempotent turn admission, one active turn per conversation and stale-revision checks; inject crash/unknown billing and prove no automatic paid-call replay.
- [x] F4.1 Persist pending questions and link fresh-turn confirmations, corrections, topic switches and stale/duplicate responses.
- [x] F4.2 Implement evidence-ref persistence/rehydration and deterministic source/hash/span/date checks, plus turn-local citation mappings and typed gap-job/merge ports; semantic reuse decisions remain fixture-driven until evaluated.
- [x] F5.1 Add conversation create/stream/history/status endpoints with the existing localhost/body/admission/cancel protections; keep stateless APIs compatible.
- [x] F5.2 Test streaming identity, duplicate request handling, conflict-before-dispatch, restart/history and no cross-conversation access or secret exposure without model calls.
- [x] F6.1 Extend current UI modules with conversations/messages/pending questions and per-turn workflow; show raw/resolved scope, chosen policy, reused/new sources and actual timing/cost.
- [x] F6.2 Inspect an explicitly labelled offline multi-turn fixture in the browser; show skipped steps and code/state, and verify load/replay/reconnect never submits a new provider request.
- [x] F7.1 Add chronological fixed-receipt conversation runner/reporting with per-turn and per-conversation denominators, policy/config identities and resource events.
- [x] F7.2 Keep mocked costs and cached-grade probes distinct from measured savings; test summary hooks, stale evidence, false premises and early exits through injected ports.
- [x] F7.3 Run appropriate offline/disposable-DB/packaging/privacy checks; verify corpus/defaults/real ledger unchanged and publish a foundation capability receipt, not a financial quality claim.

## E: strategy selection and evaluation — separate later track
- [ ] E0 Draft/review 12 synthetic development dialogues plus long-history/fault fixtures; reserve new families when available, preserve frozen 41-case data and keep future gold out of runtime. First [financial review draft](../../data/evaluation/conversation_financial_draft/README.md) is ready for human review.
- [ ] E1 Implement named policy controls behind the stable F1 interfaces: H0/H1/H2 (optional H3), Q0/Q1/Q2 and R0/R1/R2. Summary API initially fixed; no default model/strategy promotion.
- [ ] E2 Compare fixed-prefix/offline memory, rewrite/retrieval routes, K40/60/80 and E0–E4 source-compression probes separately; preserve source/financial qualifiers and estimate the entire paid round.
- [ ] E3 Before paid work, apply the standing whole-round budget gate; then compare actual closed-loop dialogue quality/cost against matched controls, keeping failures and auxiliary calls in the accounting.
- [ ] E4 Review sources and regressions; select policies/model/threshold settings only from evidence, with fallback and measured cost/quality. Update current architecture, Notion current-flow section and README when runtime changes are actually implemented.

## Suggested review checkpoints

1. **F0–F3:** durable conversation + fresh turn + deterministic injected execution + idempotent reload.
2. **F4–F6:** visible offline conversation, clarification recovery and source/state/trace plumbing.
3. **F7:** interchangeable strategy experiments can be executed and audited, with zero paid calls in the foundation checks.
4. **E0–E4:** choose semantic policies only after reviewed data, cost preflight and real paired evidence where needed.

## Scoped conversation planning

- [x] C19–C20: Separate current constraints, recent intent and explicitly referenced comparison. Validate the one-call intent and research-plan envelope, including authorized prior result selections.
- [x] C21: Wire the opt-in adapter through the graph and offline conversation handoff. Replay alternate issuers, metrics, periods and correction wording with fixed receipts. Verify legacy planner behavior and the 49-turn fixed-prefix suite without providers.

- [x] E3 scoped benchmark preparation: verify 49 chronological inputs plus two clarification controls, build the guarded runner and offline review tools, and diagnose the saved A/B traces.
- [x] E3 scoped benchmark measurement: dispatch the full batch after explicit budget approval, review answer quality and publish the stage-by-stage development findings.

- [x] C22–C24: Repair provenance and cutoff before search, preserve clarification delivery, replay real failed traces offline, and size the small provider retest.
- [x] C25–C26: Validate recent issuer provenance independently of alias recognition, isolate invalid reranker candidates, and replay the two saved failures without provider calls.
- [x] C27–C28: Reconsider eligible factual clarifications, persist validated comparison definitions and replay 12 non-deliveries with no provider calls.
- [x] C29–C30: Connect the localhost live conversation route to the shared research graph, verify PostgreSQL/trace replay with offline receipts, and document the unified entry and latest scored conditions.

## Conversation evaluation follow-up

- [x] C31–C32: Version scoped planning guidance and extend the bounded clarification check for matching visible history. Verify conflicting, unknown, and available sources offline.
- [x] C33: Publish sanitized per-turn baseline and scoped-planner rerun results; record acceptance gaps and preserve frozen inputs. See the [paired report](../../docs/conversation-results.zh-CN.md).
