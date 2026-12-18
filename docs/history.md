# Development history

[Architecture decisions and experiment trade-offs (中文)](architecture-decisions.zh-CN.md) covers retrieval, conversation memory, worker contracts, evaluation and the switch to Supervisor D.

| Increment | Work and evidence boundary |
| --- | --- |
| Initial retrieval lab | Five chunk configurations, dense/native FTS/hybrid/tree controls; v1 dev/test publication frozen |
| 001 Query planning | Metadata catalog, bounded QueryPlan and source-preserving context; no fixed financial synonym replacement in the new path |
| 002 Local baseline | DeepSeek generation, per-stage trace, shared paid-call reservations and revised20-query development evaluation |
| Rerank/context studies | Candidate/Top80/context loss analysis; wide vs focused subqueries; LLM vs dedicated CrossEncoder; dev scores not promoted automatically |
| 003 Serving | Atomic single-document publication, HNSW/IVF adapters, indexed BM25, optional regroup and actual CLI/API generation |
| 004 ANN scale | Zero-API synthetic parameter/resource experiment; pathological cluster failure retained; large fixture data subsequently removed |
| Cleanup |12 superseded runs compressed, expanded duplicates removed, current compatible paths retained; about1.13GiB fewer local report bytes |
| 005 Correctness/release | Company/FY guard fixes, long-table preservation, source coverage, paid-call preflight, six new company filings and public delivery |
| 006 Trace explorer | Local query/SSE/history UI with candidates, evidence citations and bounded safe trace projection |
| 007 Trace Studio | Connected graph, step I/O/nested calls, code map/file/function navigation, source identity and read-only published-report catalog;94 offline/corpus tests passed,7 DB tests skipped; real replay/catalog checks without new paid calls |
| 008 Public guide/main delivery | Bilingual README (project narrative consolidated into README after initial release), source-hashed public experiment exports, saved success/failure examples and privacy-reviewed screenshot;101 local tests passed,27 v2 aggregate arms recomputed |
| Repository entry points | Consolidated serving and evaluation commands, retired superseded experiment drivers and kept compact review records. The cleanup was verified with 106 offline tests. |
| 016 Local multi-turn research | Shared LangGraph research flow, PostgreSQL turn history and per-turn trace. The [multi-turn report](conversation-baseline.zh-CN.md) separates live answer scores from offline integration checks. |

Full local audit/trace artifacts are not bundled into the source repository. This public summary preserves the conclusions and limitations. A clean clone rebuilds its own data/cache using pinned SEC source manifests; it does not inherit the developer's billed usage or private keys.

This is an individual learning/portfolio project developed with AI-assisted coding and review. Repository evidence demonstrates implementation/tests; it should not be presented as independently hand-written code, production user traffic, or independently verified investment research.
