# Financial Report RAG

[简体中文](README.zh-CN.md) · [Architecture](docs/architecture.md) · [Evaluation](docs/evaluation.md) · [Setup and ingestion](docs/data-and-ingestion.md)

Ask a question about a US annual filing, check the numbers against the source, and follow up in the same conversation. For example, “How much revenue did AMD report in FY2025, and what drove the change?” The system can look up consolidated revenue, retrieve management’s explanation and show the evidence behind each part.

The measured corpus covers NVIDIA, AMD, Micron, Alphabet and Amazon. It contains 15 annual 10-K filings and one amendment, 4,961 searchable chunks and 528 source-linked annual facts. The system answers from a local publication. It cannot supply live prices or infer an undisclosed market share.

## How a turn works

The default local conversation runs **Supervisor B** in LangGraph. The Supervisor owns the plan and final answer. Both workers return results to it. Independent requests can run in parallel. When the explanation depends on a comparison, the Supervisor checks the calculation before requesting research.

```mermaid
flowchart TD
  U["Question + session"] --> S["Supervisor · resolve scope and assign tasks"]
  S -->|facts or calculations| D["Data · annual facts and formulas"]
  S -->|disclosures| R["Research · retrieve, rerank, cite"]
  S -->|missing scope or out of bounds| L["Clarify or state limits"]
  D --> V["Supervisor · verify worker results"]
  V -->|explanation depends on the result| R
  R --> V
  V -->|eligible mixed answer| W["Supervisor · write and check explanation"]
  V -->|single worker or partial result| F["Supervisor · final response"]
  W -->|accepted draft or verified fallback| F
  F --> P[("PostgreSQL · commit turn")]
  L --> P
```

| Component | Responsibility |
| --- | --- |
| [Conversation](src/finrag/serving/conversation_api.py) | Load recent committed turns and confirmed references. Keep the requested fiscal year separate from the disclosure cutoff. |
| [Planning](src/finrag/financial/staged.py) | Resolve the company, report version and requested output. Validate scope and assign each need. |
| [Data](src/finrag/financial/tools.py) | Read verified PostgreSQL facts and apply typed calculations with explicit units and periods. No model-generated SQL. |
| [Research](src/finrag/agent/graph.py) | Search annual filings with Voyage embeddings and pgvector HNSW. Rerank up to 80 candidates with an LLM and build a cited answer within an 8,000-token evidence budget. |
| [Supervisor](src/finrag/financial/workflow.py) | Verify returned facts and sources. For eligible mixed questions, [write the explanation](src/finrag/financial/synthesis.py) without replacing verified numbers. Keep the supported draft if validation fails. |

There is no independent Join node. The `financial_join` trace event records the Supervisor’s final checks. A separate Critic remains an experimental option.

## Results · December 2026

**17-turn regression across 11 conversations.** A reuses the previous run. B ran end to end with new sessions on the same previously examined questions. Both delivered 13 of 15 answerable turns and correctly declined to invent figures on two boundary cases. The first two rows score delivered answers only. The last two count missing answers as zero. Each dimension is out of 100.

| Arm · denominator | Completeness | Truthfulness | Evidence support | Relevance | Clarity |
| --- | ---: | ---: | ---: | ---: | ---: |
| A · 13 | 78.5 | 98.5 | 98.5 | 89.2 | 81.5 |
| **B · 13** | **90.8** | **98.5** | **98.5** | **90.8** | **87.7** |
| A · 15 | 68.0 | 85.3 | 85.3 | 77.3 | 70.7 |
| B · 15 | 78.7 | 85.3 | 85.3 | 78.7 | 76.0 |

| Run | Strict turns | Whole conversations | Mixed | Numeric checks | Tokens | p50 / p95 | Cost |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A | 10/17 | 4/11 | 2/5 | 13/19 | 175,750 | 7.62 / 14.09 s | $0.418 |
| B | 13/17 | 7/11 | 5/5 | 13/19 | 226,512 | 8.61 / 20.56 s | $0.537 |

B covered more of the requested explanations at higher cost. It still omitted requested inputs in two answers and failed to deliver two others. Only one of the three new passes could be attributed directly to the final writing step in a fixed-input replay. The milestone is closed. The 90% strict-turn and 80% whole-conversation acceptance targets remain unmet.

On 12 mixed development turns with upstream results held fixed, direct writing and writing with a Critic both passed 12/12. The Critic requested no revisions. [Method, limitations and earlier 41/49-turn results](docs/evaluation.md) · [Paired scores](reports/public/supervisor-direct-17.json) · [Rubric](specs/009-answer-evaluation/contracts/whole_answer_rubric.json)

## Run the local demo

Use Python 3.12 and a local PostgreSQL database with pgvector.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.lock
cp -n .env.example .env
```

Set `DATABASE_URL`, `SEC_USER_AGENT`, `VOYAGE_API_KEY` and `OPENAI_API_KEY` in `.env`. The live profile expects access to `gpt-5.6-terra`. Follow [the ingestion guide](docs/data-and-ingestion.md) to download and publish the filings and build HNSW. Publishing new embeddings may incur charges. Once the corpus is ready, run the following commands.

```bash
fr-rag-serve financial-backfill
fr-rag-serve conversation-db --live --action setup
fr-rag-serve serve
```

Open [localhost](http://127.0.0.1:8000/) and check [readiness](http://127.0.0.1:8000/readyz). Example buttons only fill the input. Sending a question can transmit queries to Voyage and relevant history, excerpts and calculations to OpenAI. Select any stage to inspect its duration, inputs, outputs, state and source code. Keep this unauthenticated demo on loopback.

- The browser allows up to **$0.15 per turn** with a separate cumulative stop. The reported regression used a $1.50 reservation ceiling per turn. Large requests can stop earlier in the demo.
- For synthetic scenarios without model calls, run `fr-rag-serve conversation-db --action setup` then `fr-rag-serve serve --conversation-mock`. This uses a separate schema.
- `serve --single` opens the earlier Research explorer. [Demo modes and API](docs/trace-explorer.md) · [Module and script map](docs/repository-layout.md)

## Development and data

Run `python -m pytest -q`, `ruff check src tests` and `python scripts/verify_public_evidence.py`. After staging changes, run `python scripts/check_publication.py`. [Development guide](docs/development.md) · [Specifications](specs/) · [Public results](reports/public/README.md)

Keep labels out of runtime inputs. Preserve filing identity, units, dates and frozen evaluation controls. Include regression tests for behavior changes. Never commit credentials, private traces or generated caches.

Filings come from SEC EDGAR. The manifests retain source links and checksums. Issuer disclosures and third-party materials retain their own terms. Historical versions of the retired PageIndex helper retain its provenance and license notices. No project-wide license has been selected.
