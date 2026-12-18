# Financial Report RAG

[简体中文](README.zh-CN.md) · [Architecture](docs/architecture.md) · [Design decisions (中文)](docs/architecture-decisions.zh-CN.md) · [Evaluation](docs/evaluation.md) · [Setup and ingestion](docs/data-and-ingestion.md)

Ask a question about a US annual filing, check the numbers against the source, and follow up in the same conversation. For example, “How much revenue did AMD report in FY2025, and what drove the change?” The system can look up consolidated revenue, retrieve management’s explanation and show the evidence behind each part.

The measured corpus covers NVIDIA, AMD, Micron, Alphabet and Amazon. It contains 15 annual 10-K filings and one amendment, 4,961 searchable chunks and 528 source-linked annual facts. The system answers from a local publication. It cannot supply live prices or infer an undisclosed market share.

## How a turn works

The local demo uses **Supervisor D**, which writes directly from filing evidence. LangGraph coordinates each turn. The Supervisor owns the plan and final answer. Both workers return results to it. Independent requests can run in parallel. When the explanation depends on a comparison, the Supervisor checks the calculation before requesting research.

```mermaid
flowchart TD
  U["Question + session"] --> S["Supervisor · resolve scope and assign tasks"]
  S -->|facts or calculations| D["Data · verify inputs and compute"]
  S -->|disclosures| R["Research · retrieve and rerank passages"]
  S -->|unclear or out of scope| L["Clarify or state limits"]
  D --> V["Supervisor · verify worker results"]
  V -->|explanation depends on the result| R
  R -->|passages and sources| V
  V -->|supported explanation| W["Supervisor · write from evidence"]
  W --> C["Check claims, scope and citations"]
  C --> F["Deliver verified answer or mark gaps"]
  V -->|numbers only or missing evidence| F
  F --> P[("PostgreSQL · commit turn")]
  L --> P
```

| Component | Responsibility |
| --- | --- |
| [Conversation](src/finrag/serving/conversation_api.py) | Load recent committed turns and confirmed references. Keep the requested fiscal year separate from the disclosure cutoff. |
| [Planning](src/finrag/financial/staged.py) | Resolve the company, report version and requested output. Validate scope and assign each need. |
| [Data](src/finrag/financial/tools.py) | Read verified PostgreSQL facts and apply typed calculations with explicit units and periods. No model-generated SQL. |
| [Research](src/finrag/agent/graph.py) | Search with Voyage and pgvector HNSW. Rerank up to 80 candidates with an LLM. Return scoped passages and sources within 8,000 evidence tokens, skipping the draft. |
| [Supervisor](src/finrag/financial/workflow.py) | Check sources and [write from evidence](src/finrag/financial/synthesis.py). A mixed answer can receive one repair. If the explanation still fails checks, preserve verified numbers and flag the gap. Numeric lookups skip prose generation. |

There is no independent Join node. The `financial_join` trace event records the Supervisor’s final checks. A separate Critic remains an experimental option.

## Results · December 2026

### How the answer changed across four designs

A mixed question asks for both a number and an explanation, such as “How much did AMD’s revenue grow, and why?” Data calculates the change. The design question was how to combine that figure with management’s explanation from the filing.

| Version | How the answer is assembled | What the experiment showed |
| --- | --- | --- |
| A · Rule-based assembly | Code combines the Data result and the Research answer using fixed rules. | The original approach passed 10 of 12 mixed turns in the development comparison. |
| B · Research draft | Research writes a cited draft. The Supervisor uses it to write the explanation alongside verified figures. | B passed 12/12. Completeness rose from 88.33 to 96.67, at the cost of a second writing step. |
| C · Draft plus Critic | A separate model reviews the worker outputs and advises the Supervisor before it writes. | C also passed 12/12. The Critic used 70,528 extra tokens and recommended no changes. We left it off. |
| **D · Evidence only (default)** | Research returns cited passages. The Supervisor writes directly from those passages and the Data result, then checks each claim. | Dropping the draft saved 41% of tokens on mixed turns in the end-to-end comparison below. |

The [12-turn study](docs/evaluation.md#fixed-input-development-comparison) reused earlier A results and held history and worker outputs fixed for B and C. The [architecture decision log (中文)](docs/architecture-decisions.zh-CN.md) traces the experiments from retrieval and memory to [the four answer designs](docs/architecture-decisions.zh-CN.md#writer).

### End-to-end comparison · Research draft vs. evidence only

We ran B and D on the same code revision with GPT-5.6 Terra and Voyage. Each handled 40 development turns and 17 previously examined regression turns in separate sessions. **Both passed 16 of 17 mixed turns.** D used fewer tokens on all 17 and was faster on 16.

Scores cover delivered answers, including partial responses, on a 100-point scale. Delivery counts use answerable turns. Both modes handled all six boundary cases correctly. These count toward strict passes.

| Panel · Mode | Delivered | Completeness | Truthfulness | Faithfulness | Relevance | Clarity |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Dev · B · Draft | 36/36 | 96.67 | 99.44 | 99.44 | 89.44 | 90.00 |
| Dev · **D · Evidence** | 36/36 | 98.89 | 98.89 | 98.89 | 90.00 | 92.78 |
| Regression · B · Draft | 13/15 | 90.77 | 98.46 | 98.46 | 89.23 | 87.69 |
| Regression · **D · Evidence** | 12/15 | 95.00 | 98.33 | 98.33 | 81.67 | 88.33 |

| Mode | Strict passes | Entire dialogues | Numeric checks | Calls | Tokens | p50 / p95 (s) | Cost |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| B · Draft | 51/57 | 17/23 | 43/49 | 179 | 820,351 | 8.36 / 13.71 | $1.9052 |
| **D · Evidence** | 52/57 | 18/23 | 42/49 | 159 | 617,834 | 7.86 / 10.50 | $1.4802 |

D used 24.7% fewer tokens and cost 22.3% less overall. Both passed 13/17 regression turns. D delivered one fewer answer. On the 12 answers both delivered, completeness tied at 95 and relevance fell from 88.33 to 81.67. The former holdout was already examined, so better generalization remains unproven.

[Methods, limitations and earlier results](docs/evaluation.md) · [Paired measurements](reports/public/supervisor-bd-57.csv) · [Rubric](specs/009-answer-evaluation/contracts/whole_answer_rubric.json)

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
- D is the default. To compare B, run `fr-rag-serve serve --financial-workflow direct`.
- For synthetic scenarios without model calls, run `fr-rag-serve conversation-db --action setup` then `fr-rag-serve serve --conversation-mock`. This uses a separate schema.
- `serve --single` opens the earlier Research explorer. [Demo modes and API](docs/trace-explorer.md) · [Module and script map](docs/repository-layout.md)

## Development and data

Run `python -m pytest -q`, `ruff check src tests` and `python scripts/verify_public_evidence.py`. After staging changes, run `python scripts/check_publication.py`. [Development guide](docs/development.md) · [Specifications](specs/) · [Public results](reports/public/README.md)

Keep labels out of runtime inputs. Preserve filing identity, units, dates and frozen evaluation controls. Include regression tests for behavior changes. Never commit credentials, private traces or generated caches.

Filings come from SEC EDGAR. The manifests retain source links and checksums. Issuer disclosures and third-party materials retain their own terms. Historical versions of the retired PageIndex helper retain its provenance and license notices. No project-wide license has been selected.
