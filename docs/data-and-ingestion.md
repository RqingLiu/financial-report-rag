# Data, chunking and ingestion

For live Supervisor conversations, use an empty local PostgreSQL database with the vector extension available. Publish the original corpus and optionally the expansion below. Then run `fr-rag-serve financial-backfill` against the archived HTML and `fr-rag-serve conversation-db --live --action setup` before serving. [Browser guide](trace-explorer.md).

## Corpus

| Group | Company | Report fiscal years | Role |
| --- | --- | --- | --- |
| Original | NVIDIA / Micron | 2024–2026 | Existing development corpus |
| Original | AMD | 2023–2025, plus FY2025 10-K/A | Existing development corpus and amendment example |
| Expansion | Alphabet (`GOOGL`; Google parent, `GOOG` alias) | 2023–2025 | Expansion corpus |
| Expansion | Amazon (`AMZN`) | 2023–2025 | Expansion corpus |

Latest-three selection was verified against SEC submissions on 2026-10-28. No FY2026 annual 10-K for Alphabet/Amazon was selected. A fiscal-year label is not a filing year: FY2025 was filed in 2026.

Original metadata stays in `data/sources.jsonl`; new metadata stays in `data/generalization/sources.jsonl`. Each row includes accession, period end, filing date, source URL and raw SHA256. Keeping a separate expansion manifest preserves the original golden dataset's input hashes. Raw filings, parsed data and embeddings are local generated data and are ignored by Git.

## Parsing and chunking

The source path is SEC HTML, not PDF/OCR. lxml removes hidden/script elements and records paragraphs, tables, images, Item labels, DOM locators and canonical character offsets. Tables retain raw HTML/cells and an expanded merged-cell grid. Images are unverified source records, not visual evidence.

The serving selection is `structure_512_table_context`: structure-aware chunks, target 512 / overlap 64 proxy tokens, company/FY metadata prefixes, table-row groups and nearby title/unit text. The first-four-row header assumption is heuristic. A short/fat table is retained as a whole when needed; indivisible rows may exceed the target. Ingestion checks parsed non-image text coverage before paying for embeddings. This does not prove no raw HTML was missed or every financial column was understood.

The long-table fix reproduces all original 2,759 selected chunk payloads exactly. Existing indexes/labels were not silently rewritten; the six new filings use the same selected configuration/model/dimension. They produce 2,202 additional chunks, bringing serving to 16 filings / 4,961 chunks.

## Original corpus setup

After configuring PostgreSQL/pgvector and `.env` as described in the main README:

```bash
fr-rag-serve download
fr-rag-serve init
# Publish pinned files directly, without a duplicate research database:
python scripts/ingest_manifest.py --manifest data/sources.jsonl --companies configs/companies.json
# After reviewing the source inventory:
python scripts/ingest_manifest.py --manifest data/sources.jsonl --companies configs/companies.json --publish
fr-rag-serve ann
fr-rag-serve aliases --metadata configs/serving_company_aliases.json
```

`download` reuses pinned metadata and cached bytes. The manifest publisher passes each filing and trusted company metadata through the same `ingest_html` preflight, parse, chunk, cached embedding and atomic publication path as single-file ingestion. New embedding inputs may cost money. Identical published filings are skipped before embedding. `init` initializes only the selected serving namespace. Run `ingest_manifest.py` without `--publish` first to inspect sources; add `--publish` to explicitly publish.

The previous `index → bootstrap` setup depended on now-retired research schemas. It is historical, not a prerequisite for a fresh serving deployment.

## Expansion setup

```bash
python -m finrag.ingestion.generalization download
python -m finrag.ingestion.generalization prepare
python -m finrag.ingestion.generalization publish
```

`download` retrieves and hash-checks the six pinned filings. `prepare` parses, chunks, audits source coverage and estimates uncached cost without calling a model. `publish` is explicit: it reruns preflight and uses the existing shared billing ledger and stop threshold, then publishes each document atomically. Previously published identical documents skip embedding even if the local vector cache was removed. Changed identity/hash metadata is rejected before paid embedding, and publication rechecks inside the transaction.

This expansion made71 document-embedding requests /660,147 provider tokens. Conservative list-price estimate: **$0.01320294**, excluding unknown free-credit/discount treatment; not an invoice. Pricing basis: [Voyage official pricing](https://docs.voyageai.com/docs/pricing), checked2026-10-28. No generated answers or labels were purchased for the new companies.

New local reading files are under `data/generalization/processed/`; the source manifest provides browser links to the originals. New questions can use one company, compare Google Cloud/AWS, or compare cash generation/capital spending, while retaining explicit year and accounting scope.

## Any new filing

The trusted CLI accepts metadata separately from HTML:

```bash
fr-rag-serve ingest --html path/to/report.html --metadata path/to/metadata.json
```

Metadata JSON shape:

```json
{
  "filing": {
    "id": "EXAMPLE_FY2025", "ticker": "EXAMPLE", "cik": 123,
    "fiscal_year": 2025, "form": "10-K", "accession": "SEC-accession",
    "period_end": "2025-12-31", "filed_at": "2026-02-01",
    "source_url": "https://www.sec.gov/Archives/edgar/data/..."
  },
  "company": {"ticker": "EXAMPLE", "cik": 123, "name": "Example Corporation", "aliases": ["Example"]}
}
```

File-size/document-chunk bounds apply. Publication includes metadata, blocks, vectors, lexical postings/statistics and a completion marker in one transaction. HNSW automatically receives inserted rows; IVF distribution/retraining maintenance remains an explicit operation. No unauthenticated ingestion endpoint is exposed over HTTP.

## Verify a publication

Run the [release audit](../src/finrag/serving/publication_audit.py) against a stable publication before taking a backup. Retain the successful JSON report and the original manifests separately from the database. Use the target serving profile, its archived SEC HTML and every manifest in the release.

```bash
python -m finrag.serving.cli --config configs/conversation-memory-evaluation.json \
  verify-publication --financial --archive data/raw \
  --manifest data/sources.jsonl --manifest data/generalization/sources.jsonl
```

A nonzero exit blocks promotion. Check that `coverage.expected` matches the approved release, with zero missing, unexpected or changed filings. Duplicate IDs and accessions are rejected. Omitting the manifests runs an internal consistency check only. A smaller, internally consistent restore can pass that check.

In one read-only database snapshot, the audit checks source hashes, signed blocks and chunks, index counts and vector search availability. It recomputes BM25 term frequencies and document frequencies from the signed text. With `--financial`, it re-extracts the configured annual facts from each original filing and compares the rows to PostgreSQL. All checks run offline, outside the request and readiness paths.

### Verify a restore

1. Restore into a separate PostgreSQL database with compatible pgvector and collation settings. Keep the serving namespace and profile aligned. A filing-only backup includes `documents`, `publications`, `blocks`, `indexes`, `chunks`, `postings`, `term_stats` and `financial_facts`. It excludes session history, graph checkpoints, the billing ledger and the SEC HTML archive.
2. Point the verification process at the restored database. Repeat the command above with `--expected-vector-sha256 "$TRUSTED_VECTOR_SHA256"`, using the original report's `vector_sha256`. Require `checks.vector_identity` to pass. The digest covers each ordered chunk ID and the stored vector in binary PostgreSQL format. Recheck compatibility separately for database or extension upgrades.
3. Compare sample BM25, exact and approximate searches and deterministic financial receipts with the source. Rebuilt approximate indexes can change neighbor order. Measure retrieval quality separately before routing traffic.

The audit does not regenerate embeddings or prove that the original model produced the intended vectors. A local index restore does not verify user data recovery, failover, or live model latency.
