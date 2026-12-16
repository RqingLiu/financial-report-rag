"""Local dependency probes. No model, publication, migration or billing operations."""

from decimal import Decimal

from psycopg import sql

from finrag.core.config import ROOT
from finrag.serving.conversations import APP_TABLES, SCHEMA_VERSION
from finrag.serving.resources import credentials_configured, resources, shared_budget


def check_conversation_store(repo):
    from langgraph.checkpoint.postgres import PostgresSaver

    state = repo.inspect()
    tables = {*APP_TABLES, "checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations"}
    return (
        state["version"] == SCHEMA_VERSION and tables <= set(state["tables"])
        and state["checkpoint_version"] == len(PostgresSaver.MIGRATIONS) - 1
    )


def check_index(store, *, financial):
    """Look for usable publications in this revision, never a table in a different namespace."""
    with store.connection.transaction():
        store.connection.execute("SET TRANSACTION READ ONLY")
        row = store.connection.execute(sql.SQL(
            "SELECT EXISTS (SELECT 1 FROM {} p JOIN {} c USING (index_id,document_id) "
            "WHERE p.index_id=%s AND p.chunks>0) AS available"
        ).format(store.table("publications"), store.table("chunks")), (store.index_id,)).fetchone()
        checks = {"published_index": row["available"], "vector_search": store.vector_ready()}
        if financial:
            row = store.connection.execute(sql.SQL(
                "SELECT EXISTS (SELECT 1 FROM {} f JOIN {} p USING(index_id,document_id,signature) "
                "JOIN {} d ON d.id=f.document_id AND d.metadata->>'sha256'=f.document_hash "
                "WHERE f.index_id=%s AND f.version=%s) AS available"
            ).format(store.table("financial_facts"), store.table("publications"), store.table("documents")),
                (store.index_id, store.config.financial_facts_version)).fetchone()
            checks["financial_facts"] = row["available"]
    return checks


def check_budget(config):
    if not (ROOT / "data/cache/baseline/budget.jsonl").is_file():
        return False
    snapshot = shared_budget(config).snapshot(read_only=True)
    free = (Decimal(snapshot["stop_usd"]) - Decimal(snapshot["known_peak_list_cost_usd"])
            - Decimal(snapshot["unresolved_reserved_usd"]))
    return not snapshot["halted"] and free > 0 and free >= (config.run_policy.max_request_usd or 0)


def dependency_status(config, factory=None, *, live=False):
    checks = {}
    financial = False
    if factory:
        try:
            with factory("readiness") as service:
                financial = bool(getattr(service, "financial_workflow", None))
                checks["conversation_store"] = check_conversation_store(service.repository)
        except Exception:  # noqa: BLE001 — only stable component names cross the API boundary.
            checks["conversation_store"] = False
        if not live:
            return checks
    checks["graph"] = config.engine == "langgraph"
    try:
        checks["credentials_configured"] = credentials_configured(config._browser_chat)
    except Exception:  # noqa: BLE001
        checks["credentials_configured"] = False
    try:
        checks["request_headroom"] = check_budget(config)
    except Exception:  # noqa: BLE001
        checks["request_headroom"] = False
    try:
        with resources(config, models=False) as (store, *_):
            checks.update(check_index(store, financial=financial))
    except Exception:  # noqa: BLE001
        checks["publication_store"] = False
    return checks
