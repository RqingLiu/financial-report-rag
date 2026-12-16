"""Read-only release audit, separate from the low-cost readiness probe."""

import hashlib
import re
from collections import Counter

from psycopg import sql

from finrag.core.files import digest, read_jsonl
from finrag.core.models import Filing
from finrag.financial.facts import extract_facts
from finrag.financial.store import EXTENDED_VERSION
from finrag.retrieval.lexical import terms
from finrag.retrieval.store import publication_signature
from finrag.serving.errors import ServingError


def archive_bytes(archive, filing, limit):
    path = (archive / f"{filing.id}.html").resolve()
    if not path.is_relative_to(archive.resolve()):
        raise ServingError("financial_archive_path")
    with path.open("rb") as source:
        raw = source.read(limit + 1)
    if len(raw) > limit:
        raise ServingError("financial_archive_limit")
    return raw


def matches_facts(store, filing, raw, catalog, signature):
    version = store.config.financial_facts_version
    expected = extract_facts(
        raw, filing, catalog.filings, allow_productive_assets=version == EXTENDED_VERSION
    )
    rows = store.connection.execute(
        sql.SQL(
            "SELECT signature,document_hash,ticker,filed,metric,fact_fy,anchor,fact FROM {} "
            "WHERE index_id=%s AND version=%s AND document_id=%s"
        ).format(store.table("financial_facts")),
        (store.index_id, version, filing.id),
    ).fetchall()
    actual = {r["anchor"]: r for r in rows}
    for fact in expected:
        row = actual.pop(fact.anchor, None)
        if row != {
            "signature": signature,
            "document_hash": filing.sha256,
            "ticker": filing.ticker,
            "filed": fact.filed,
            "metric": fact.metric,
            "fact_fy": fact.fact_fy,
            "anchor": fact.anchor,
            "fact": fact.model_dump(mode="json"),
        }:
            return False, len(rows)
    return not actual, len(rows)


def expected_filings(manifests):
    """Only explicit, independently retained release inputs establish completeness."""
    expected, accessions = {}, set()
    for path in manifests:
        try:
            rows = read_jsonl(path)
            if not rows:
                raise ValueError
            for row in rows:
                filing = Filing.model_validate(row, strict=True)
                if (not filing.id.strip() or not filing.accession.strip()
                        or not re.fullmatch(r"[a-f0-9]{64}", filing.sha256 or "")):
                    raise ValueError
                if filing.id in expected or filing.accession in accessions:
                    raise ServingError("duplicate_release_filing")
                expected[filing.id] = filing
                accessions.add(filing.accession)
        except ServingError:
            raise
        except (OSError, ValueError):
            raise ServingError("invalid_release_manifest") from None
    if not expected:
        raise ServingError("empty_release_manifest")
    return expected


def check_lexical_index(store):
    """Rebuild expected frequencies from the signed text, independently of retrieval."""
    table = store.table
    query = sql.SQL("""
        SELECT c.payload->>'embedding_text' AS content, p.weights
        FROM (SELECT id,payload FROM {} WHERE index_id=%s) c
        FULL JOIN (
            SELECT chunk_id, json_object_agg(term,tf) AS weights FROM {}
            WHERE index_id=%s GROUP BY chunk_id
        ) p ON p.chunk_id=c.id
    """).format(table("chunks"), table("postings"))
    df = Counter()
    valid = True
    with store.connection.cursor(name="audit_lexical") as cursor:
        cursor.itersize = 128
        cursor.execute(query, (store.index_id, store.index_id))
        for row in cursor:
            if row["content"] is None:
                valid = False
                continue
            expected = terms(row["content"])
            valid &= dict(expected) == (row["weights"] or {})
            df.update(expected.keys())
    stats = sql.SQL("SELECT term,df FROM {} WHERE index_id=%s").format(table("term_stats"))
    with store.connection.cursor(name="audit_stats") as cursor:
        cursor.execute(stats, (store.index_id,))
        for row in cursor:
            if df.pop(row["term"], None) != row["df"]:
                return valid, False
    return valid, not df


def vector_fingerprint(store):
    """Binary COPY preserves pgvector floats and frames each ID and vector."""
    statement = sql.SQL(
        'COPY (SELECT id,embedding FROM {} WHERE index_id={} ORDER BY id COLLATE "C") TO STDOUT (FORMAT BINARY)'
    ).format(store.table("chunks"), sql.Literal(store.index_id))
    checksum = hashlib.sha256()
    with store.connection.cursor() as cursor, cursor.copy(statement) as rows:
        for row in rows:
            checksum.update(row)
    return checksum.hexdigest()


def verify_publication(store, archive, *, financial=False, manifests=None, expected_vector_sha256=None):
    """Hold one stable revision and load only one filing's payloads at a time."""
    expected = expected_filings(manifests) if manifests is not None else None
    coverage = vector_sha256 = None
    db, table = store.connection, store.table
    checks = {"sources": True, "signatures": True, "chunk_rows": True}
    chunks = blocks = length = facts = 0
    with db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        catalog = store.catalog()
        checks["vector_search"] = store.vector_ready()
        publication = {
            r["document_id"]: r
            for r in db.execute(
                sql.SQL("SELECT document_id, signature, chunks FROM {} WHERE index_id=%s").format(
                    table("publications")
                ),
                (store.index_id,),
            )
        }
        checks["catalog"] = bool(publication) and set(publication) == set(catalog.by_id)
        if expected is not None:
            actual = catalog.by_id
            coverage = {
                "expected": len(expected),
                "missing": len(expected.keys() - actual.keys()),
                "unexpected": len(actual.keys() - expected.keys()),
                "changed": sum(expected[k] != actual[k] for k in expected.keys() & actual.keys()),
            }
            checks["manifest"] = not any(coverage[k] for k in ("missing", "unexpected", "changed"))
        if expected is not None or expected_vector_sha256 is not None:
            vector_sha256 = vector_fingerprint(store)
        if expected_vector_sha256 is not None:
            checks["vector_identity"] = vector_sha256 == expected_vector_sha256
        if financial:
            checks["financial_facts"] = True
        for key, record in publication.items():
            filing = catalog.by_id[key]
            raw = archive_bytes(archive, filing, store.config.max_raw_bytes)
            valid_source = digest(raw) == filing.sha256
            checks["sources"] &= valid_source
            payloads = []
            for name in ("blocks", "chunks"):
                fields = (
                    "id,payload"
                    if name == "blocks"
                    else (
                        "id,payload,index_id,dl,content,filed_at,vector_norm(embedding)>0 AS nonzero"
                    )
                )
                rows = db.execute(
                    sql.SQL("SELECT {} FROM {} WHERE document_id=%s").format(
                        sql.SQL(fields), table(name)
                    ),
                    (key,),
                )
                batch = []
                for row in rows:
                    item = row["payload"]
                    batch.append(item)
                    checks["signatures"] &= item["id"] == row["id"] and item["document_id"] == key
                    if name == "chunks":
                        length += row["dl"]
                        checks["chunk_rows"] &= (
                            item["index_id"] == row["index_id"] == store.index_id
                            and row["content"] == item["embedding_text"]
                            and row["dl"] == sum(terms(item["embedding_text"]).values())
                            and row["filed_at"].isoformat() == filing.filed_at
                            and row["nonzero"]
                        )
                payloads.append(batch)
            blocks += len(payloads[0])
            chunks += len(payloads[1])
            checks["chunk_rows"] &= len(payloads[1]) == record["chunks"] > 0
            checks["signatures"] &= (
                publication_signature(filing, store.index_config, *payloads) == record["signature"]
            )
            if financial:
                if not valid_source:
                    checks["financial_facts"] = False
                    continue
                ok, count = matches_facts(store, filing, raw, catalog, record["signature"])
                checks["financial_facts"] &= ok
                facts += count
        checks["bm25_postings"], checks["bm25_statistics"] = check_lexical_index(store)
        index = db.execute(
            sql.SQL(
                "SELECT config,n,length,(SELECT count(*) FROM {} WHERE index_id=i.id) AS actual FROM {} i WHERE id=%s"
            ).format(table("chunks"), table("indexes")),
            (store.index_id,),
        ).fetchone()
        checks["index_config"] = bool(index and index["config"] == store.index_config.model_dump(mode="json"))
        checks["index_counts"] = bool(
            index and index["n"] == index["actual"] == chunks and index["length"] == length
        )
        if financial:
            total = db.execute(
                sql.SQL("SELECT count(*) AS n FROM {} WHERE index_id=%s AND version=%s").format(
                    table("financial_facts")
                ),
                (store.index_id, store.config.financial_facts_version),
            ).fetchone()
            checks["financial_facts"] &= total["n"] == facts > 0
    return {
        "ok": all(checks.values()),
        "checks": checks,
        "coverage": coverage,
        "vector_sha256": vector_sha256,
        "documents": len(publication),
        "blocks": blocks,
        "chunks": chunks,
        "facts": facts if financial else None,
    }
