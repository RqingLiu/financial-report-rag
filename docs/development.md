# Development, tests and scope

[Run the default B conversation](../README.md#run-the-local-demo) · [Review execution modes](trace-explorer.md) · [Validate the latest paired scores](evaluation.md).

## Code map

| Area | Key files |
| --- | --- |
| Filing discovery/cache | `src/finrag/ingestion/acquire.py` |
| HTML/offsets, chunks | `ingestion/parse.py`, `ingestion/chunk.py`, `core/models.py` |
| Serving publication/query SQL | `ingestion/publish.py`, `retrieval/store.py`, `retrieval/lexical.py` |
| QueryPlan and scope guard | `agent/planner.py`, `agent/scope.py`, `retrieval/search.py` |
| Rerank/context/answer | `retrieval/rerank.py`, `retrieval/evidence.py`, `retrieval/context.py`, `answering/generation.py` |
| Providers/cost/trace | `providers/embedding.py`, `providers/llm.py`, `providers/voyage.py`, `core/tracing.py` |
| Current entry/API | `serving/cli.py`, `serving/runtime.py`, `serving/api.py` |
| Browser / safe trace and code projection | `serving/static/`, `serving/explorer.py`, `serving/code_view.py` ([usage](trace-explorer.md)) |
| New issuer preparation | `ingestion/generalization.py`, `configs/generalization_companies.json` |
| Experiments/gold | `evaluation/`: run, answers, rubric and source-span metrics |

Use **`fr-rag-serve`** (or `python -m finrag.serving.cli`) for the current query→rerank→generation path. `fr-rag` is now an alias for this same CLI (a small compatibility entry also supports existing installations). Old research drivers and the archive have been deleted. Current evaluation commands live under `finrag.evaluation`; use `python -m finrag.evaluation --help`. See [repository layout](repository-layout.md).

## Follow a conversation in code

The browser calls `serving/conversation_api.py`. Its live factory wraps the Research executor in `financial/workflow.py:FinancialTurnExecutor`. B uses `financial/staged.py` for planning, `financial/short_dialogue.py` for history and `financial/synthesis.py` for supported mixed answers. The graph below is the Research branch.

### Research execution

Paths below are relative to this repository, `financial-report-rag/`. Use Cmd+P in the editor to find a path. `agent/runner.py:execute` starts a request; `agent/graph.py:build_graph` defines nodes and edges; `agent/nodes.py` calls the algorithms. A graph node can contain several operations, such as reranking and context assembly. [All ten nodes, edge conditions and state flow](repository-layout.md#langgraph节点边与模块怎么串起来). The browser's **Code map** provides clickable functions and dynamically resolved current line numbers from `serving/code_view.py`.

| Workflow | Repository implementation | Responsibility |
| --- | --- | --- |
| HTTP / request lifecycle | `src/finrag/serving/api.py:create_app` → `src/finrag/serving/runtime.py:query` → `agent/runner.py:execute` | Receive request, bind resources/control, invoke graph and persist trace |
| Graph wiring | `src/finrag/agent/graph.py:build_graph`, `after_plan`, `after_gate` | Register nodes and choose conditional edges |
| Node adapters | `src/finrag/agent/nodes.py` | Read/write RunState and invoke planner/retrieval/answering modules |
| Published filings | `src/finrag/retrieval/store.py:LiveStore.catalog` → `src/finrag/agent/planner.py:Catalog.metadata` | Join published DB documents; apply disclosure cutoff to planner metadata |
| Planner | `src/finrag/agent/planner.py:plan_request`, `validate_plan`; `src/finrag/agent/scope.py` | Needs/tasks/query generation; company/FY/constraint validation |
| Query embeddings | `src/finrag/retrieval/search.py:PlannedRetriever.search` → `src/finrag/providers/voyage.py:DocumentEmbedder._request` | Query batching/cache and Voyage adapter |
| Retrieval | `src/finrag/retrieval/search.py:prepare_searches`, `PlannedRetriever.search` → `src/finrag/retrieval/store.py:LiveStore.search` | Scope-specific jobs and actual pgvector/lexical SQL |
| Fusion | `src/finrag/retrieval/search.py:rank_records` | RRF, source deduplication and task/group interleaving |
| Rerank | `src/finrag/retrieval/selection.py:select_context` → `src/finrag/retrieval/evidence.py:candidates_for_rerank` → `src/finrag/retrieval/rerank.py:grade_candidates` | Top80 selection, source-line payload, batched LLM grades/cache/validation |
| Context | `src/finrag/retrieval/evidence.py:select_reranked` | Source overlap, table expansion, evidence/prompt budgets |
| Answer | `src/finrag/answering/generation.py:answer_messages`, `generate_answer` | Need-aligned generation and citation/shape validation |
| Research delivery | `src/finrag/answering/research_delivery.py:refine_research_delivery` | Check repeated fiscal dates, issuer qualifiers and inline monetary units on supported Research sections. Compare `presentation_audit.edits` with `raw_json_answer` in the generation trace. |
| Shared model transport | `src/finrag/providers/llm.py:DeepSeek.generate` | Real DeepSeek API calls, usage and shared budget; used by planner/rerank/answer |

The default reranker is **LLM reranking with DeepSeek Flash**, not mocked scores and not the embedding API. Each batch contains question/needs and candidate source lines; cached batches do not make new requests. `src/finrag/providers/voyage.py:CrossEncoder.rank` supports the optional dedicated Voyage reranker but is not enabled by `configs/serving.json`.

**Published filings** means the database catalog, not a source-code directory. Original HTML exists locally under ignored `data/raw/`; tracked manifests are `data/sources.jsonl` and `data/generalization/sources.jsonl`. `src/finrag/ingestion/publish.py:ingest_html` connects HTML → `ingestion/parse.py` → `ingestion/chunk.py` → embeddings → `LiveStore.publish`. Online queries read published DB metadata/chunks instead of reparsing local HTML for each request.

## Validation

```bash
pytest -q
ruff check src tests
python -m pip check
# Local PostgreSQL and source corpus must already exist:
FINRAG_INTEGRATION=1 pytest -q
python scripts/build_golden_v2.py --check
```

Tests marked `corpus` require the ignored downloaded/processed files. They are explicitly skipped in a clean checkout rather than replaced with fake evidence. Current opt-in DB tests use disposable fixture namespaces and do not call paid models. Do not point tests at an unrelated database.

The frozen golden builder is left unchanged for hash reproducibility; it has legacy script-style lint issues. Current CI lints `src/` and `tests/`. The retired vendor code is no longer bundled.

## Spec-driven changes

`specs/` contains requirements, plan and completion tasks for each increment; `.specify/` contains the constitution/templates. These are engineering artifacts, not runtime agent skills. Update the relevant spec before changing scope or behavior, add outcome/boundary regressions, then sync architecture and validation. Shared Spec Kit skills under `.agents/skills/` are optional development tooling.

Preserve original gold/config/release markers. A new question variant of an already tuned intent is development data. A new unseen intent can be held out. Do not load references/answer labels in query planning or retrieval. Changes to source/chunk output need an explicit version/migration assessment; the current table bug fix was checked byte-for-byte against the original corpus.

## GitHub workflow

This project has its own repository, independent of the parent learning directory. A repository holds the project's files and shared commit history; branches point to different lines of development inside that same repository. A separate repository per project is a common choice, not a Git requirement (a monorepo can contain several projects).

`main` is the default delivered baseline. New increments use `codex/<feature>` branches, versioned specs, a pull request against main and CI before merging. The original `codex/correctness-release` branch is retained as release history; main was established at the same delivered commit, without rewriting history. Local checking out a branch changes the files in this checkout; a push publishes commits, and a PR proposes their merge—it does not itself merge them.

```bash
git switch main
git pull --ff-only
git switch -c codex/your-feature
# edit, verify, review staged contents and commit
git push -u origin codex/your-feature
gh pr create --base main
```

Avoid committing on main for routine feature work. Merge after reviewing the diff and CI; use ordinary commits or a revert to preserve understandable history. Public GitHub source does not expose the ignored database, local credentials or full traces.

Visibility belongs to the **repository**, not an individual branch. Every pushed branch in this public repository is publicly readable; branch protection does not hide it. Unpushed local changes remain local. Private development requires an independent private repository or local-only work. The completed Trace Studio increment (007) is included in the authorized bilingual-guide/main delivery (008).

## Publication and local artifacts

`.env`, raw/processed/cache files, local logs, complete traces and archives are ignored. The public repository includes source metadata, reviewed evaluation data, compact sanitized receipts and reproducible code. The historical archive and experimental drivers were deleted. Published summaries retain their original conditions; they do not promise replay of removed raw runs.

Before committing:

```bash
git add .
python scripts/check_publication.py
```

The scanner reads the actual Git index, checks size, token/private-key patterns, password-bearing database URLs, private home paths and matches to local credential values without printing them. It is a practical guard, not proof of absence of every possible secret. Never commit credentials or paste them into issues/logs. Regenerate caches outside Git.

Use Python 3.12 on macOS or Linux. The ledger requires POSIX file locking. The runtime and evaluation dependencies have separate lock files.

Use `python -m pytest -q` with `requirements-evaluation.lock` installed. The package root keeps the CLI and model compatibility entry points. See the [current code map](repository-layout.md) for file locations.

## Local spending limits and health checks

The default live server uses the OpenAI ledger account. Set a cumulative ceiling with `FINRAG_SERVING_OPENAI_LIMIT_USD` in the private environment. DeepSeek comparison modes use `FINRAG_SERVING_DEEPSEEK_LIMIT_USD`. An optional shared project limit is mutually exclusive with the active provider limit. The server checks reservations before making a request.

Both accounts share one append-only ledger. Each reservation belongs to its initiating account, including its retrieval calls. Legacy unassigned retrieval counts toward DeepSeek. A missing settlement continues to consume headroom until reconciled with the provider. Never clear the ledger to unblock a run.

| Probe | Scope |
| --- | --- |
| `GET /livez` | Process responds |
| `GET /readiness` | Local budget summary only |
| `GET /readyz` | Checks enabled dependencies and headroom for a full request. Returns HTTP 503 on failure |
| `GET /health` | Published document count and index method |

The probes do not generate answers or contact model providers. A successful local probe says nothing about upstream availability, answer quality, authentication for public use or multi-host concurrency. Keep the demo on loopback.

## Same-host worker limits

The CLI server shares `max_inflight` across its HTTP workers through `data/cache/baseline/http-slots`. The mock demo uses `mock-slots` instead. Embedded applications must pass the same trusted `admission_root` to each `create_app` instance to share capacity. Omitting it keeps admission process-local.

Use a private local POSIX filesystem and the same configuration on all workers. Do not delete or replace the slot directory while workers are active. Drain running work before changing the ceiling. A mismatch with an active pool returns 503. A worker exit releases the file lease automatically. It does not settle an unknown provider charge or unlock the interrupted conversation. The recovery checks below still apply.

The local admission tests use simulated provider operations and disposable files. They do not validate multi-host traffic, a public identity provider or external model throughput.

```bash
python -m pytest -q tests/test_host_admission.py
```

## Conversation recovery checks

Run against a local PostgreSQL instance prepared as described in the README. The API tests create disposable schemas and block paid transport.

```bash
FINRAG_CONVERSATION_INTEGRATION=1 python -m pytest -q tests/test_conversation_api.py tests/test_conversation_repository.py
```

The tests interrupt a request between admission and its first event, exercise two independent sessions, check overload and replay committed requests through a new app. A duplicate client key must refer to the same input. If a stream stops, read the saved turn before deciding whether to retry. A new client key represents a new request and may incur a new charge.

A settled planning call can be followed by cancellation, deadline expiry or a local failure. The coordinator releases unused answer capacity before deciding whether to lock the session. A known provider charge still counts. Any unresolved reservation, explicit provider uncertainty or cleanup failure blocks new turns. Reusing the original client key returns its receipt without another call.

For new conversation executions, the server-generated turn ID is also the trace and reservation `run_id`. Earlier runs used an independent trace ID. Do not infer that a legacy charge was zero if the turn ID has no ledger match. The lease token is private and must never be used as a trace identifier.

A running receipt after a process crash requires manual review. Verify that the original worker has stopped, inspect the reservation ledger and reconcile unknown charges before any further paid work. The repository's operator-only interruption method fences late commits. The HTTP API cannot force an incomplete paid request to run again. Process-local admission does not enforce capacity across replicas.

### Verify restored conversations

Drain requests and stop writers before recording a trusted snapshot. The [conversation audit](../src/finrag/serving/conversation_audit.py) reads a consistent PostgreSQL snapshot without starting workers, calling models or changing the ledger. Use the same namespace on both databases. Omit `--live` for the separate demo namespace.

```bash
python -m finrag.serving.cli conversation-db --action verify --live
```

Record the successful report's `state_sha256` independently of the backup. Retain the database, trace storage and billing ledger under separate access controls. After restoring into a separate database, point the verification process at that database and run the comparison with the previously recorded digest.

```bash
python -m finrag.serving.cli conversation-db --action verify --live \
  --expected-state-sha256 "$TRUSTED_STATE_SHA256"
```

A nonzero exit requires review. The auditor checks the schema, turns, client keys, revision sequence, evidence mirror and eligible source turns. It reconstructs scope, baselines and pending clarifications from committed receipts under the current code. Compare like versions before a migration. On a failed scan the report omits incomplete totals. Without a trusted digest, missing whole conversations or modified answer text can appear internally consistent.

The digest covers stored application state and turn receipts, excluding lease tokens. Evidence rows are checked against those receipts. LangGraph checkpoint content, external trace files and the account ledger are outside the digest. Matching a snapshot does not show that it contains activity after the backup. Check for later requests and unresolved charges separately before accepting traffic. Do not replay incomplete requests from checkpoints.

The [restore tests](../tests/test_conversation_restore.py) require local PostgreSQL server and client tools on PATH and a non-root account. They create a temporary password-authenticated cluster with a private Unix socket and synthetic users. They do not use the configured serving database.

```bash
FINRAG_RECOVERY_INTEGRATION=1 python -m pytest -q tests/test_conversation_restore.py
```
