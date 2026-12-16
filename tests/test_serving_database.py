"""Actual DB contracts in disposable namespaces, never fixture data in serving reports."""

import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from psycopg import sql

from finrag.core.config import settings
from finrag.core.files import digest
from finrag.core.models import Block, Chunk, Filing, IndexConfig
from finrag.retrieval.store import LiveStore
from finrag.serving.config import ServingConfig
from finrag.serving.errors import ServingError

pytestmark = pytest.mark.skipif(
    os.getenv("FINRAG_INTEGRATION") != "1", reason="opt-in local PostgreSQL"
)


@pytest.fixture
def fixture():
    cfg = ServingConfig(namespace="finrag_live_t" + uuid4().hex, vector_search="exact")
    ix = IndexConfig(name="fixture", chunk_size=128, overlap=0, dimension=4)
    store = LiveStore(settings().database_url.get_secret_value(), cfg, ix)
    store.initialize()
    try:
        yield store
    finally:
        store.connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(store.ns))
        store.close()


def record(store, doc="opaque-source", year=2024):
    f = Filing(
        id=doc,
        ticker="NEWCO",
        cik=456,
        fiscal_year=year,
        form="10-K",
        accession=doc + "-accession",
        period_end=f"{year}-01-01",
        filed_at=f"{year}-02-01",
        source_url="https://example.test",
    )
    b = Block(
        id=doc + "-block",
        document_id=doc,
        ordinal=0,
        kind="text",
        section="Item 7",
        text="revenue revenue inventory growth",
        start=0,
        end=32,
        locator={},
    )
    c = Chunk(
        id=doc + "-chunk",
        document_id=doc,
        index_id=store.index_id,
        section="Item 7",
        text=b.text,
        embedding_text=b.text,
        tokens=4,
        spans=[{"block_id": b.id, "start": 0, "end": len(b.text)}],
        block_ids=[b.id],
    )
    return f, b, c


def test_segment_metadata_refresh_checks_original_filing_and_preserves_publication(fixture):
    store = fixture
    filing, block, chunk = record(store)
    raw = b"""
    <html><ix:header><xbrli:context id="s">
      <xbrldi:explicitMember dimension="us-gaap:StatementBusinessSegmentsAxis">
        newco:NetworkCloudServicesSegmentMember
      </xbrldi:explicitMember>
    </xbrli:context></ix:header>
    <table><tr><td>NCS</td><td><ix:nonFraction contextRef="s">40</ix:nonFraction></td></tr></table>
    </html>"""
    filing = filing.model_copy(update={"sha256": digest(raw)})
    store.publish(filing, [block], [chunk], [[1, 0, 0, 0]])
    before = store.publication(filing.id)
    with pytest.raises(ServingError, match="raw_checksum_mismatch"):
        store.refresh_segment_labels(filing.id, raw + b" ")
    labels = {"NCS": "newco:NetworkCloudServicesSegmentMember"}
    assert store.refresh_segment_labels(filing.id, raw)["segment_labels"] == labels
    assert store.refresh_segment_labels(filing.id, raw)["segment_labels"] == labels
    assert store.publication(filing.id) == before
    assert not store.catalog().business_mentions("NCS revenue", "2025-01-01")
    store.config = store.config.model_copy(update={"segment_routing": True})
    assert store.catalog().business_mentions("NCS revenue", "2025-01-01") == {"NCS": "NEWCO"}


def test_publish_rollback_idempotency_and_reader_isolation(fixture):
    store = fixture
    f, b, c = record(store)
    assert store.publish(f, [b], [c], [[1, 0, 0, 0]])["status"] == "published"
    assert store.publish(f, [b], [c], [[1, 0, 0, 0]])["status"] == "unchanged"
    assert store.catalog().by_id[f.id].ticker == "NEWCO"
    assert store.search(store.index_id, [f.id], "2023-01-01", 10, vector=[1, 0, 0, 0]) == []
    assert store.search(store.index_id, [], "2026-01-01", 10, query="revenue") == []
    assert (
        store.search(store.index_id, [f.id], "2026-01-01", 10, query="revenue")[0].chunk.id == c.id
    )
    with pytest.raises(ValueError, match="immutable_publication"):
        store.publish(f, [b], [c.model_copy(update={"text": "changed"})], [[1, 0, 0, 0]])
    f2, b2, c2 = record(store, "opaque-other", 2025)
    # Inject DB failure after documents/blocks/chunks/postings have been inserted.
    store.connection.execute(
        sql.SQL(
            "ALTER TABLE {} ADD CONSTRAINT reject_new CHECK(document_id <> 'opaque-other')"
        ).format(store.table("publications"))
    )
    from psycopg.errors import CheckViolation

    with pytest.raises(CheckViolation):
        store.publish(f2, [b2], [c2], [[0, 1, 0, 0]])
    assert f2.id not in store.catalog().by_id
    assert (
        store.connection.execute(
            sql.SQL("SELECT n FROM {}").format(store.table("indexes"))
        ).fetchone()["n"]
        == 1
    )
    store.connection.execute(
        sql.SQL("ALTER TABLE {} DROP CONSTRAINT reject_new").format(store.table("publications"))
    )
    reader = LiveStore(settings().database_url.get_secret_value(), store.config, store.index_config)
    try:
        with reader.connection.transaction():
            reader.connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            assert len(reader.catalog().filings) == 1
            with ThreadPoolExecutor(1) as pool:
                assert (
                    pool.submit(store.publish, f2, [b2], [c2], [[0, 1, 0, 0]]).result()["status"]
                    == "published"
                )
            assert len(reader.catalog().filings) == 1
        assert len(reader.catalog().filings) == 2
    finally:
        reader.close()


@pytest.mark.parametrize("kind", ["hnsw", "ivfflat"])
def test_ann_actual_index_usage_and_filtered_scope(fixture, kind):
    store = fixture
    f, b, c = record(store)
    import random

    rng = random.Random(23)
    chunks = [c.model_copy(update={"id": c.id + str(i)}) for i in range(160)]
    vectors = [[rng.random() for _ in range(4)] for _ in chunks]
    store.publish(f, [b], chunks, vectors)
    expected = store.search(store.index_id, [f.id], "2026-01-01", 10, vector=vectors[0])
    store.build_ann(kind, lists=8)
    store.config = store.config.model_copy(
        update={"vector_search": kind, "ivf_probes": 3, "ivf_max_probes": 8}
    )
    found = store.search(store.index_id, [f.id], "2026-01-01", 10, vector=vectors[0])
    assert len({h.chunk.id for h in found} & {h.chunk.id for h in expected}) >= 9
    explanation = store.search(
        store.index_id, [f.id], "2026-01-01", 10, vector=vectors[0], explain=True
    )
    assert "chunks_" + kind in str(explanation)
    assert store.search(store.index_id, [f.id], "2023-01-01", 10, vector=vectors[0]) == []
    assert store.search(store.index_id, ["wrong"], "2026-01-01", 10, vector=vectors[0]) == []


@pytest.mark.corpus
def test_full_html_new_metadata_ingestion_and_retry(fixture):
    from finrag.core.config import ROOT
    from finrag.ingestion.publish import ingest_html

    class FakeEmbedding:
        def embed(self, texts, input_type):
            assert input_type == "document"
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    # Synthetic issuer used only in disposable namespace: tests plumbing, not source quality.
    store = fixture
    filing, _, _ = record(store, "independent-opaque-new-report")
    result = ingest_html(ROOT / "data/raw/NVDA_FY2026.html", filing, store, FakeEmbedding())
    assert result["status"] == "published" and result["chunks"] > 100
    assert store.catalog().by_id[filing.id].ticker == "NEWCO"
    assert (
        ingest_html(ROOT / "data/raw/NVDA_FY2026.html", filing, store, FakeEmbedding())["status"]
        == "unchanged"
    )
    missing = filing.model_copy(update={"id": "bad", "accession": "bad", "sha256": "bad"})
    with pytest.raises(ValueError, match="checksum"):
        ingest_html(ROOT / "data/raw/NVDA_FY2026.html", missing, store, FakeEmbedding())
    assert "bad" not in store.catalog().by_id


@pytest.mark.corpus
def test_preflight_rejects_conflict_and_aliases_are_metadata(fixture):
    from finrag.ingestion.publish import ingest_html

    class NoCalls:
        def embed(self, *args, **kwargs):
            raise AssertionError("preflight must finish before embedding")

    store = fixture
    f, b, c = record(store)
    store.publish(f, [b], [c], [[1, 0, 0, 0]])
    assert store.preflight(f)["status"] == "unchanged"
    from finrag.agent.policy import RunControl, RunPolicy, bind_control

    with bind_control(RunControl("alias-publication", RunPolicy())):
        before = store.catalog()
        assert before.mentions("新公司收入") == set()
        assert store.catalog() is before
        assert store.register_aliases("NEWCO", ["新公司"])["documents"] == 1
        assert store.catalog().mentions("新公司收入") == {"NEWCO"}
    from finrag.core.config import ROOT

    # Same document ID but different source metadata/hash must fail without a provider call.
    with pytest.raises(ValueError, match="immutable_source_conflict"):
        ingest_html(ROOT / "data/raw/NVDA_FY2026.html", f, store, NoCalls())


def test_real_timeout_rolls_back_before_one_recovery(fixture):
    store = fixture
    f, b, c = record(store)
    store.publish(f, [b], [c], [[1, 0, 0, 0]])
    original = store._search_once
    attempts = []

    def transient(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            with store.connection.transaction():
                store.connection.execute("SET LOCAL statement_timeout='1ms'")
                store.connection.execute("SELECT pg_sleep(0.02)")
        return original(*args, **kwargs)

    store._search_once = transient
    hits = store.search(store.index_id, [f.id], "2026-10-11", 1, vector=[1, 0, 0, 0])
    assert len(attempts) == 2 and hits[0].chunk.id == c.id
    assert store.search_diagnostics[0]["status"] == "statement_timeout"
    assert store.search_diagnostics[1]["status"] == "ok"
    assert store.timeout_retries_remaining == 0


def test_langgraph_matches_reference_with_real_sql_and_context(fixture, tmp_path, monkeypatch):
    """Actual SQL/source assembly with fixed model receipts, not a financial-quality score."""
    import json
    from types import SimpleNamespace

    from finrag.agent import nodes, reference
    from finrag.agent.planner import Request
    from finrag.agent.runner import execute

    f, b, c = record(fixture)
    fixture.publish(f, [b], [c], [[1, 0, 0, 0]])
    cfg = fixture.config.model_copy(update={"reranker": "none"})
    request = Request(question="NEWCO FY2024 revenue", as_of="2026-11-08")
    plan = {
        "action": "retrieve",
        "as_of": "2026-11-08",
        "companies": [{"ticker": "NEWCO", "source_mention": "NEWCO", "report_years": [2024]}],
        "period_basis": "report_fy",
        "period_interpretation": "report FY",
        "temporal_scope": {
            "analysis_period": "FY2024",
            "source": "user_question",
            "source_quote": "FY2024",
            "rationale": "Use the explicit user report year",
        },
        "needs": [{"id": "n1", "description": "revenue", "source_quote": "revenue"}],
        "tasks": [
            {
                "id": "t1",
                "need_ids": ["n1"],
                "tickers": ["NEWCO"],
                "dense_queries": ["revenue"],
                "keywords": ["revenue"],
            }
        ],
    }

    class Model:
        def __init__(self):
            self.messages = []

        def generate(self, messages, **kwargs):
            self.messages.append(messages)
            value = (
                plan
                if kwargs.get("purpose") == "query_planning"
                else {
                    "sections": [
                        {
                            "need_id": "n1",
                            "status": "supported",
                            "answer": "Revenue [E1]",
                            "citations": ["E1"],
                            "missing_evidence": [],
                        }
                    ],
                    "limitations": [],
                }
            )
            return {"answer": json.dumps(value), "finish_reason": "stop"}

    embedder = SimpleNamespace(
        embed=lambda texts, **_: [[1, 0, 0, 0] for _ in texts],
        events=[],
        model=fixture.index_config.embedding_model,
        dimension=fixture.index_config.dimension,
    )
    old_model, new_model = Model(), Model()
    monkeypatch.setattr(reference, "ROOT", tmp_path / "reference")
    monkeypatch.setattr(nodes, "ROOT", tmp_path / "graph")
    old = execute(
        request, cfg.model_copy(update={"engine": "sequential"}), fixture, old_model, embedder
    )
    new = execute(request, cfg, fixture, new_model, embedder)
    assert old["status"] == new["status"] == "generated", (
        old.get("error"),
        new.get("error"),
        [(s["name"], s["status"]) for s in new["stages"]],
    )
    assert old_model.messages == new_model.messages
    for key in ("plan", "runtime_evidence", "generation"):
        assert old[key] == new[key]
    assert old["retrieval"]["final_hits"] == new["retrieval"]["final_hits"]


def test_published_conversation_source_adapter_reads_current_block_and_chunk(fixture):
    from datetime import date

    from finrag.agent.conversation_evidence import PublishedSourceReader, validate_reference
    from finrag.agent.planner import ConfirmedContext
    from finrag.agent.state import EvidenceRef
    from finrag.core.files import digest

    filing, block, chunk = record(fixture)
    filing.sha256 = "a" * 64
    fixture.publish(filing, [block], [chunk], [[1, 0, 0, 0]])
    ref = EvidenceRef(
        id="E1",
        source_turn_id="test",
        document_id=filing.id,
        accession=filing.accession,
        document_hash=filing.sha256,
        publication_id=fixture.publication(filing.id)["signature"],
        filed_at=filing.filed_at,
        block_id=block.id,
        chunk_id=chunk.id,
        start=0,
        end=len(block.text),
        report_fy=filing.fiscal_year,
        quote_hash=digest(block.text),
    )
    reader = PublishedSourceReader(fixture)
    source = reader.read(ref)
    assert source.text == block.text
    scope = ConfirmedContext(ticker=filing.ticker, report_years=[filing.fiscal_year])
    assert validate_reference(ref, source, scope, date(2026, 11, 16), relevant=True)["accepted"]
    assert reader.read(ref.model_copy(update={"block_id": "missing"})) is None
    assert not validate_reference(
        ref.model_copy(update={"chunk_id": "missing"}),
        reader.read(ref.model_copy(update={"chunk_id": "missing"})),
        scope,
        date(2026, 11, 16),
        relevant=True,
    )["accepted"]


def test_probe_needs_usable_publication_and_requested_ann(fixture):
    from finrag.serving.readiness import check_index

    store = fixture
    assert not check_index(store, financial=False)["published_index"]
    filing, block, chunk = record(store)
    store.publish(filing, [block], [chunk], [[1, 0, 0, 0]])
    assert all(check_index(store, financial=False).values())
    store.config = store.config.model_copy(update={"vector_search": "hnsw"})
    assert not check_index(store, financial=False)["vector_search"]
    store.build_ann("hnsw")
    assert all(check_index(store, financial=False).values())


@pytest.mark.parametrize("case", ["duplicate", "distance", "partial"])
def test_readiness_and_search_reject_incompatible_anns(fixture, case):
    from finrag.serving.readiness import check_index

    store = fixture
    filing, block, chunk = record(store)
    store.publish(filing, [block], [chunk], [[1, 0, 0, 0]])
    store.config = store.config.model_copy(update={"vector_search": "hnsw"})
    if case == "duplicate":
        store.build_ann()
    op = sql.SQL("vector_l2_ops") if case == "distance" else sql.SQL("vector_cosine_ops")
    where = sql.SQL(" WHERE dl>0") if case == "partial" else sql.SQL("")
    store.connection.execute(sql.SQL(
        "CREATE INDEX alternate ON {} USING hnsw(embedding {}){}"
    ).format(store.table("chunks"), op, where))
    assert not check_index(store, financial=False)["vector_search"]
    with pytest.raises(ServingError, match="requested_ann_index_not_available"):
        store.search(store.index_id, [filing.id], "2026-01-01", 1, vector=[1, 0, 0, 0])


def test_release_check_detects_corrupt_payload_content_and_counts(fixture, tmp_path):
    from finrag.serving.publication_audit import verify_publication

    store = fixture
    raw = b"Local verification fixture"
    for year in (2022, 2023):
        filing, block, chunk = record(store, f"doc-{year}", year)
        filing = filing.model_copy(update={"sha256": digest(raw)})
        (tmp_path / f"{filing.id}.html").write_bytes(raw)
        store.publish(filing, [block], [chunk], [[1, 0, 0, 0]])
    result = verify_publication(store, tmp_path)
    assert result["ok"] and result["documents"] == result["chunks"] == 2
    assert result["facts"] is None
    store.connection.execute(sql.SQL(
        "UPDATE {} SET content='changed', dl=dl+1 WHERE id=%s"
    ).format(store.table("chunks")), (chunk.id,))
    store.connection.execute(sql.SQL(
        "UPDATE {} SET payload=jsonb_set(payload,ARRAY['text'],to_jsonb('other'::text)) WHERE id=%s"
    ).format(store.table("blocks")), (block.id,))
    (tmp_path / f"{filing.id}.html").write_bytes(b"changed")
    after = verify_publication(store, tmp_path)
    assert not after["ok"]
    assert {k for k, ok in after["checks"].items() if not ok} == {
        "index_counts", "signatures", "chunk_rows", "sources"
    }
    assert verify_publication(store, tmp_path) == after


@pytest.mark.corpus
def test_release_check_requires_all_financial_rows_to_match_their_sources(fixture):
    from finrag.core.config import ROOT
    from finrag.core.files import read_jsonl
    from finrag.financial.store import publish_facts
    from finrag.serving.publication_audit import verify_publication

    store = fixture
    archive = ROOT / "data/raw"
    filing = next(Filing.model_validate(row) for row in read_jsonl(ROOT / "data/sources.jsonl")
                  if row["form"] == "10-K")
    _, block, chunk = record(store, filing.id)
    store.publish(filing, [block], [chunk], [[1, 0, 0, 0]])
    n = publish_facts(store, filing, (archive / f"{filing.id}.html").read_bytes(), store.catalog())
    result = verify_publication(store, archive, financial=True)
    assert result["ok"] and result["facts"] == n > 1
    table = store.table("financial_facts")
    store.connection.execute(sql.SQL(
        "UPDATE {} SET fact_fy=fact_fy+1 WHERE anchor=(SELECT min(anchor) FROM {})"
    ).format(table, table))
    changed = verify_publication(store, archive, financial=True)
    assert not changed["checks"]["financial_facts"] and changed["facts"] == n
    store.connection.execute(sql.SQL("DELETE FROM {} WHERE anchor=(SELECT min(anchor) FROM {})").format(table, table))
    missing = verify_publication(store, archive, financial=True)
    assert not missing["ok"] and missing["facts"] == n - 1


def test_release_check_detects_offsetting_lengths_and_config_drift(fixture, tmp_path):
    from finrag.serving.publication_audit import verify_publication

    store = fixture
    raw = b"Filing for index drift check"
    for year in (2022, 2023):
        filing, block, chunk = record(store, f"doc-{year}", year)
        filing = filing.model_copy(update={"sha256": digest(raw)})
        (tmp_path / f"{filing.id}.html").write_bytes(raw)
        store.publish(filing, [block], [chunk], [[1, 0, 0, 0]])
    assert verify_publication(store, tmp_path)["ok"]
    store.connection.execute(sql.SQL(
        "UPDATE {} SET dl=dl+CASE WHEN id=%s THEN 1 ELSE -1 END"
    ).format(store.table("chunks")), (chunk.id,))
    store.connection.execute(sql.SQL(
        "UPDATE {} SET config=jsonb_set(config,ARRAY['dimension'],'11'::jsonb)"
    ).format(store.table("indexes")))
    after = verify_publication(store, tmp_path)
    assert not after["ok"] and after["checks"]["index_counts"]
    assert not after["checks"]["chunk_rows"] and not after["checks"]["index_config"]


@pytest.mark.parametrize("change", ["term_swap", "missing", "injected", "statistics"])
def test_publication_audit_checks_retrieval_rows(fixture, tmp_path, change):
    from finrag.serving.publication_audit import verify_publication

    store = fixture
    raw = b"lexical audit fixture"
    filing, block, chunk = record(store)
    filing = filing.model_copy(update={"sha256": digest(raw)})
    (tmp_path / f"{filing.id}.html").write_bytes(raw)
    store.publish(filing, [block], [chunk], [[1, 0, 0, 0]])
    assert verify_publication(store, tmp_path)["ok"]
    statement = {
        "term_swap": "UPDATE {p} SET tf=3-tf WHERE term IN ('inventory','revenue')",
        "missing": "DELETE FROM {p} WHERE term='inventory'",
        "injected": "INSERT INTO {p} SELECT chunk_id,index_id,'newterm',1 FROM {p} LIMIT 1",
        "statistics": "UPDATE {s} SET df=df+1 WHERE term='growth'",
    }[change]
    store.connection.execute(sql.SQL(statement).format(p=store.table("postings"), s=store.table("term_stats")))
    result = verify_publication(store, tmp_path)
    assert not result["ok"]
    assert not result["checks"]["bm25_statistics" if change == "statistics" else "bm25_postings"]


def test_publication_manifest_catches_consistent_but_incomplete_restore(fixture, tmp_path):
    from finrag.serving.publication_audit import verify_publication

    store = fixture
    manifests = []
    for year in (2023, 2024):
        filing, block, chunk = record(store, f"release-{year}", year)
        raw = f"public report {year}".encode()
        filing = filing.model_copy(update={"sha256": digest(raw)})
        manifest = tmp_path / f"{year}.jsonl"
        manifest.write_text(filing.model_dump_json() + "\n")
        manifests.append(manifest)
        if year == 2024:
            # The smaller release is internally consistent and has no orphaned rows.
            assert verify_publication(store, tmp_path)["ok"]
            before = verify_publication(store, tmp_path, manifests=manifests)
            assert not before["ok"] and before["coverage"]["missing"] == 1
        (tmp_path / f"{filing.id}.html").write_bytes(raw)
        store.publish(filing, [block], [chunk], [[1, 0, 0, 0]])
    assert verify_publication(store, tmp_path, manifests=manifests[::-1])["ok"]
    extra = verify_publication(store, tmp_path, manifests=manifests[:1])
    assert not extra["ok"] and extra["coverage"]["unexpected"] == 1
    manifest.write_text(filing.model_copy(update={"filed_at": "2024-08-20"}).model_dump_json())
    changed = verify_publication(store, tmp_path, manifests=manifests)
    assert not changed["ok"] and changed["coverage"]["changed"] == 1
    assert not changed["checks"]["manifest"]
    assert verify_publication(store, tmp_path)["coverage"] is None


def test_restore_pins_embedding_assignments(fixture, tmp_path):
    from finrag.serving.publication_audit import verify_publication

    store = fixture
    manifest = tmp_path / "release.jsonl"
    for year in (2024, 2023):
        filing, block, chunk = record(store, f"item-{year}", year)
        raw = filing.id.encode()
        filing = filing.model_copy(update={"sha256": digest(raw)})
        with manifest.open("a") as stream:
            print(filing.model_dump_json(), file=stream)
        (tmp_path / f"{filing.id}.html").write_bytes(raw)
        store.publish(filing, [block], [chunk], [[1, 0, 0, 0] if year == 2024 else [0, 1, 0, 0]])
    original = verify_publication(store, tmp_path, manifests=[manifest])
    checksum = original["vector_sha256"]
    assert original["ok"] and len(checksum) == 64
    opts = {"manifests": [manifest], "expected_vector_sha256": checksum}
    assert verify_publication(store, tmp_path, **opts)["ok"]
    store.connection.execute(sql.SQL(
        "UPDATE {} SET embedding=CASE WHEN document_id='item-2024' "
        "THEN '[0,1,0,0]'::vector ELSE '[1,0,0,0]'::vector END"
    ).format(store.table("chunks")))
    changed = verify_publication(store, tmp_path, **opts)
    assert changed["vector_sha256"] != checksum
    assert not changed["ok"] and not changed["checks"]["vector_identity"]
    assert all(value for key, value in changed["checks"].items() if key != "vector_identity")
