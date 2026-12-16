"""Atomic financial backfill and bounded reads from the published filing index."""

from psycopg import sql
from psycopg.types.json import Jsonb

from finrag.agent.policy import current_control
from finrag.financial.facts import Fact, extract_facts

VERSION = "annual-facts-v2"
EXTENDED_VERSION = "annual-facts-v3"


def publish_facts(store, filing, raw, catalog):
    version = store.config.financial_facts_version
    rows = extract_facts(raw, filing, catalog.filings, allow_productive_assets=version == EXTENDED_VERSION)
    with store.connection.transaction():
        signature = store.connection.execute(
            sql.SQL(
                "SELECT p.signature,d.metadata FROM {} p JOIN {} d ON p.document_id=d.id "
                "WHERE p.document_id=%s AND p.index_id=%s AND d.metadata->>'sha256'=%s FOR UPDATE OF p"
            ).format(store.table("publications"), store.table("documents")),
            (filing.id, store.index_id, filing.sha256),
        ).fetchone()
        if signature is None or any(
            signature["metadata"][field] != getattr(filing, field)
            for field in ("ticker", "cik", "accession", "filed_at", "period_end", "form", "fiscal_year")
        ):
            raise ValueError("financial_filing_not_published")
        store.connection.execute(sql.SQL(
            "CREATE TABLE IF NOT EXISTS {} (index_id text NOT NULL, document_id text NOT NULL,"
            " version text NOT NULL, signature text NOT NULL, document_hash text NOT NULL,"
            " ticker text NOT NULL, filed date NOT NULL, metric text NOT NULL, fact_fy int NOT NULL,"
            " anchor text NOT NULL, fact jsonb NOT NULL,"
            " PRIMARY KEY (index_id, document_id, version, anchor))"
        ).format(store.table("financial_facts")))
        store.connection.execute(sql.SQL(
            "CREATE INDEX IF NOT EXISTS financial_facts_scope "
            "ON {} (index_id, version, ticker, metric, fact_fy, filed)"
        ).format(store.table("financial_facts")))
        store.connection.execute(
            sql.SQL(
                "DELETE FROM {} WHERE index_id=%s AND document_id=%s AND version=%s"
            ).format(store.table("financial_facts")),
            (store.index_id, filing.id, version),
        )
        if rows:
            with store.connection.cursor() as cursor:
                cursor.executemany(
                    sql.SQL("INSERT INTO {} VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)").format(
                        store.table("financial_facts")
                    ),
                    [
                        (store.index_id, filing.id, version, signature["signature"], filing.sha256,
                         filing.ticker, filing.filed_at, row.metric, row.fact_fy, row.anchor,
                         Jsonb(row.model_dump(mode="json")))
                        for row in rows
                    ],
                )
    return len(rows)


def read_facts(store, task, cutoff, report_ids):
    control = current_control()
    if control:
        control.before_sql()
    with store.connection.transaction():
        store.connection.execute("SET TRANSACTION READ ONLY")
        timeout = control.sql_timeout_ms(store.config.sql_timeout_ms) if control else store.config.sql_timeout_ms
        store.connection.execute("SELECT set_config('statement_timeout',%s,true)", (str(timeout),))
        rows = store.connection.execute(
            sql.SQL(
                "SELECT f.fact FROM {} f JOIN {} p "
                "ON f.index_id=p.index_id AND f.document_id=p.document_id AND f.signature=p.signature "
                "JOIN {} d ON d.id=f.document_id AND d.metadata->>'sha256'=f.document_hash "
                "WHERE f.index_id=%s AND f.version=%s AND f.ticker=ANY(%s) AND f.filed<=%s "
                "AND f.metric=ANY(%s) AND f.fact_fy=ANY(%s) "
                "AND (%s OR f.document_id=ANY(%s)) ORDER BY f.filed DESC, f.document_id LIMIT 513"
            ).format(store.table("financial_facts"), store.table("publications"), store.table("documents")),
            (store.index_id, store.config.financial_facts_version, sorted({t.ticker for t in task.targets}), cutoff,
             list(task.metrics), sorted({t.year for t in task.targets}), not report_ids, report_ids),
        ).fetchall()
    if len(rows) > 512:
        raise ValueError("financial_fact_read_limit")
    return [Fact.model_validate(row["fact"]) for row in rows]
