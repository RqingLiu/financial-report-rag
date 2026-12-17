# Workflow explorer

Run `fr-rag-serve serve` after [publishing the corpus and setting up the live schema](../README.md#run-the-local-demo). Open [the conversation page](http://127.0.0.1:8000/). Startup and viewing saved turns make no paid calls. Example buttons only fill the composer. Sending a live turn may call OpenAI and Voyage.

| Launcher option | Page at / |
| --- | --- |
| No flags, `--conversation-live` or `--financial-workflow supervisor` / `evidence` | Supervisor D with bounded planning and window memory. Research returns cited passages. |
| `--financial-workflow direct` | Supervisor B with a Research draft for mixed answers. |
| `--conversation-mock` | Synthetic scenarios, separate PostgreSQL namespace and paid requests disabled |
| `--single` | Standalone Research explorer |
| `--financial-workflow legacy`, `tools` or `research` | Older DeepSeek execution modes for comparison |

The live launcher uses the [conversation profile](../configs/conversation-memory-evaluation.json), OpenAI GPT-5.6 Terra and Voyage. The standalone query CLI still uses its own profile. The live server exposes a standalone Research view at `/single` using that server’s selected provider. Confirm the active settings at `/conversations/config`. The app is unauthenticated and loopback only.

Check `/readyz` for dependencies and `/readiness` for local ledger status. Each live Supervisor profile caps requests at $0.15 and defaults to a cumulative $4.90 OpenAI stop. A local `FINRAG_SERVING_OPENAI_LIMIT_USD` can override the cumulative amount. Do not combine it with `FINRAG_SERVING_PROJECT_LIMIT_USD`. Browser limits do not authorize experiment jobs. Existing usage and outstanding reservations still count.

## Read a conversation trace

The task strip follows the recorded turn. Select history, understanding, scope, assignment, dispatch, Data, Research, writing or delivery to inspect the inputs, outputs, duration, available state and code. A clarification can return before dispatch. The parallel marker means independent workers. A dependent explanation starts after the Supervisor verifies the calculation. In D, inspect `supervisor_research_answer` for pure disclosures and `supervisor_evidence_write.outputs.claim_checks` for mixed answers. A rejected explanation can receive one repair. If it still fails, the Supervisor keeps checked numbers and marks the missing explanation. The event `financial_join` records final checks in the Supervisor. There is no independent Join node.

## Standalone Research explorer

1. **Question:** enter analysis years in natural language when needed. Advanced options hold the information cutoff (today by default), optional reading background and typed confirmed-context JSON. The cutoff limits public filings, not analysis years. Missing periods may use all eligible report coverage with an explicit answer notice; material ambiguity prompts clarification. A new request begins only through Run. Cancellation is cooperative; in-flight calls may still settle.
2. **Actual workflow:** graph-owned nodes/edges, observed path, status and inclusive node duration. Optional regroup/calculate are hidden until enabled or explicitly shown. Resource setup is shown separately. A node completing successfully does not establish financial correctness.
3. **Step inspector:** responsibility, recorded timestamps, input/output summaries, business state before/after with changed fields, nested model/SQL spans and code locations. New `plan.temporal_scope` records `analysis_period`, `source`, `source_quote` and `rationale`; the inspector summarizes these alongside selected report years and the disclosure cutoff. Old plans without this annotation are not reconstructed. State is allowlisted and bounded: large candidate collections use IDs/counts instead of repeated text or vectors. Unrecorded and clipped data remain explicit.
4. **Results:** source-preserving answer rendering, clickable citations, final evidence, filtered coarse candidates/grades/context decisions, actual QueryPlan and original question. Retrieved text is rendered as text, never executable HTML. Reranker grades are model predictions.
5. **Saved runs:** select a local query or managed evaluation run/case. The existing 41-case baseline is accessible without copying it into query logs. Playback advances through recorded nodes at a one-second interval. The inspector shows the measured durations.

Old baseline traces contain node count summaries and detailed stage spans but no complete business-state snapshots. The page says so rather than reconstructing historical state from current data. New graph executions capture bounded state. If an explicitly labeled offline contract fixture is present locally, it demonstrates new state capture using mocked dependencies; it is not a real financial answer or a benchmark result.

## Timing, events and source identity

`agent/graph.py` owns registration and conditional routing. `core/tracing.py` assigns event sequences; node/stage events have separate safe projections in `serving/explorer.py`. Nested spans carry the node operation ID. The browser reconciles events by identity and uses the terminal snapshot as authoritative; refreshing or reconnecting does not resubmit a paid request.

Request wall time includes resource setup/cleanup. Node time includes its nested operations, so do not add child times again. The live elapsed timer is provisional. Displayed costs are recorded conservative estimates, not invoices or the cost of replay. There are no online Recall/accuracy scores.

Each node has adapter, graph and algorithm references. New traces record relative source path, function, line and SHA. The Code tab serves bounded snippets from the **current checkout** and flags hash differences; old records without identity are not historical code snapshots. Code references do not claim every optional function executed.

## Files

| Area | Responsibility |
|---|---|
| `agent/graph.py` | Real graph, node observations and workflow metadata |
| `core/tracing.py`, `core/observations.py` | Sequence/operation identity and safe bounded state capture |
| `serving/api.py` | Same-origin localhost API, SSE, cancellation, readiness and admission |
| `serving/explorer.py` | Allowlisted node/stage/state/result projections |
| `serving/history.py` | Managed local run discovery and bounded case reads |
| `serving/code_view.py` | Fixed source-symbol registry; current line/hash/snippets |
| `static/js/main.js` | UI lifecycle, selectors, playback and explicit query submission |
| `static/js/transport.js` | POST/SSE parsing and read-only API requests |
| `static/js/state.js` | Live-event reducer and playback visibility |
| `static/js/workflow.js` | Node/path/status/timing overview |
| `static/js/inspector.js` | State changes, child calls and implementation viewer |
| `static/js/results.js` | Answers, evidence, candidate decisions and plan |
| `static/js/dom.js`, `static/css/style.css` | Safe DOM helpers, responsive layout and visual styles |

## HTTP contracts and access boundaries

| Route | Behavior |
|---|---|
| `GET /` / `/static/...` | Packaged module-based application |
| `GET /workflow` | Graph-owned node metadata and compiled edges, no DB/model setup |
| `GET /readiness` | Read-only budget status; no credential or reservation IDs |
| `GET /health` | Database/index readiness; no paid model call |
| `GET /runs` | Up to 50 eligible managed evaluation runs plus recent live query IDs; small manifests only |
| `GET /runs/{run}/cases/{case}` | Registered run membership and bounded, symlink-safe trace projection |
| `GET /traces` / `/traces/{uuid}` | Backward-compatible live history, strict UUID validation |
| `GET /code/{component}` / `/components` | Fixed registry, bounded source excerpts; no arbitrary file reader |
| `POST /query` / `/query/stream` | Same actual runtime; potentially paid, existing controls apply |
| `POST /queries/{id}/cancel` | Signal active request cancellation; no instant-preemption promise |

No ingestion, shell, arbitrary SQL, raw prompts or general file access is exposed over HTTP. Raw traces, credentials, caches, local evaluation reviews and fixture artifacts remain ignored by Git. This is a loopback research UI, not a public multi-tenant deployment.

## Verification

Provider-free regressions check graph parity, streamed node/state events, source identity, clipping/privacy, managed run membership/symlinks, original UUID routes, cancellation and assets. Wheel verification confirms nested JS/CSS packaging. Browser checks use recorded baseline results plus an explicitly labeled offline fixture; they do not establish new financial-answer quality.
