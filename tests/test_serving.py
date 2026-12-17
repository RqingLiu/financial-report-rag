"""Serving contracts: evidence grouping, cache concurrency, API admission and paid adapters."""

import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_planning import filing, plan

from finrag.agent.planner import Catalog, PipelineConfig, PlanRejected, Task
from finrag.agent.regroup import validate_regroup
from finrag.core.files import atomic_json
from finrag.providers.llm import Budget, ProviderFailure
from finrag.providers.voyage import CrossEncoder, DocumentEmbedder
from finrag.retrieval.lexical import query_terms, terms
from finrag.retrieval.search import prepare_searches
from finrag.serving.api import Admission, create_app
from finrag.serving.config import ServingConfig


def test_concurrent_atomic_cache_write(tmp_path):
    path = tmp_path / "cache.json"
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda i: atomic_json(path, {"value": i, "text": "x" * 10000}), range(50)))
    assert json.loads(path.read_text())["value"] in range(50)
    assert not list(tmp_path.glob("*.tmp"))


def test_regroup_allows_cross_company_but_enforces_scope_needs_and_sql():
    cat = Catalog([filing("ACME"), filing("OTHER")])
    cfg = PipelineConfig(fts_weight=0)
    original = plan(
        ("ACME", "OTHER"),
        tasks=[
            Task(
                id="a",
                need_ids=["n1"],
                tickers=["ACME"],
                dense_queries=["revenue", "risks"],
                keywords=["revenue"],
            ),
            Task(
                id="b",
                need_ids=["n1"],
                tickers=["OTHER"],
                dense_queries=["revenue", "risks"],
                keywords=["revenue"],
            ),
        ],
    )
    shared = [
        Task(
            id="x",
            need_ids=["n1"],
            tickers=["ACME", "OTHER"],
            dense_queries=["statement revenue", "operating risks"],
            keywords=["revenue"],
        )
    ]
    revised = validate_regroup(original, shared, cat, cfg)
    assert (
        len(prepare_searches(original, cat, cfg)) == len(prepare_searches(revised, cat, cfg)) == 4
    )
    for bad in (
        [shared[0].model_copy(update={"tickers": ["ACME"]})],
        [shared[0].model_copy(update={"need_ids": ["unknown"]})],
        [*shared, shared[0].model_copy(update={"id": "extra"})],
    ):
        with pytest.raises(PlanRejected):
            validate_regroup(original, bad, cat, cfg)


def test_crossencoder_validates_ids_and_repeated_query_billing(tmp_path):
    calls = []

    def respond(req):
        calls.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "usage": {"total_tokens": 100},
                "data": [
                    {"index": 1, "relevance_score": 0.9},
                    {"index": 0, "relevance_score": 0.1},
                ],
            },
        )

    budget = Budget(tmp_path / "budget")
    ce = CrossEncoder("test", budget, tmp_path / "cache", transport=httpx.MockTransport(respond))
    try:
        scores, event = ce.rank("query", ["a", "b"])
        assert scores[1] > scores[0] and not event["cached"]
        assert ce.rank("query", ["a", "b"])[1]["cached"]
        assert len(calls) == 1 and calls[0]["truncation"] is False
        assert Decimal(budget.snapshot()["known_peak_list_cost_usd"]) == Decimal(".000002")
    finally:
        ce.close()
    ce = CrossEncoder(
        "test",
        budget,
        tmp_path / "bad",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    "usage": {"total_tokens": 1},
                    "data": [
                        {"index": 0, "relevance_score": 1},
                        {"index": 0, "relevance_score": 1},
                    ],
                },
            )
        ),
    )
    try:
        with pytest.raises(ProviderFailure, match="indices_invalid"):
            ce.rank("q", ["a", "b"])
    finally:
        ce.close()


def test_document_embedding_uses_document_role_and_shared_budget(tmp_path):
    emb = DocumentEmbedder(
        "test", tmp_path / "emb", dimension=2, shared_budget=Budget(tmp_path / "budget")
    )
    emb.client.close()
    calls = []

    def respond(req):
        calls.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={"usage": {"total_tokens": 4}, "data": [{"index": 0, "embedding": [1.0, 0.0]}]},
        )

    emb.client = httpx.Client(
        base_url="https://example.test", transport=httpx.MockTransport(respond)
    )
    emb.paid.client = emb.client
    try:
        assert emb.embed(["text"], input_type="document") == [[1.0, 0.0]]
        assert calls[0]["input_type"] == "document"
    finally:
        emb.close()


def test_api_input_admission_and_safe_errors(monkeypatch):
    cfg = ServingConfig(max_inflight=1)
    gate = Admission(1)
    with gate.enter(), pytest.raises(HTTPException) as caught, gate.enter():
        pass
    assert caught.value.status_code == 429
    with gate.enter():
        pass
    monkeypatch.setattr(
        "finrag.serving.api.query",
        lambda *args, **kwargs: {
            "query_id": "q",
            "status": "clarify",
            "plan": {"clarification_questions": ["Which company?"]},
            "runtime_evidence": [],
        },
    )
    client = TestClient(create_app(cfg))
    assert client.post("/query", json={"question": "hi", "as_of": "2025-01-01"}).status_code == 200
    assert client.post("/query", json={"question": "hi"}).status_code == 422
    assert client.post("/query", content=b"x" * 100001).status_code == 413
    monkeypatch.setattr(
        "finrag.serving.api.query",
        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("password secret")),
    )
    response = client.post("/query", json={"question": "hi", "as_of": "2025-01-01"})
    assert response.status_code == 503 and "secret" not in response.text


def test_bm25_tokenization_is_explicit_and_bounded():
    assert terms("Revenue REVENUE HBM3E") == {"revenue": 2, "hbm3e": 1}
    assert query_terms("Revenue revenue") == ["revenue"]
    with pytest.raises(ValueError, match="term_limit"):
        query_terms(" ".join("t" + str(i) for i in range(33)))
    with pytest.raises(ValueError):
        ServingConfig(namespace="finrag;DROP")


def test_api_rejects_excess_queries_before_worker_queue(monkeypatch):
    from threading import Event

    started, release = Event(), Event()

    def slow(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return {"query_id": "q", "status": "clarify", "plan": {}, "runtime_evidence": []}

    monkeypatch.setattr("finrag.serving.api.query", slow)
    client = TestClient(create_app(ServingConfig(max_inflight=1)))
    payload = {"question": "hi", "as_of": "2025-01-01"}
    with ThreadPoolExecutor(2) as pool:
        future = pool.submit(client.post, "/query", json=payload)
        assert started.wait(3)
        try:
            assert client.post("/query", json=payload).status_code == 429
        finally:
            release.set()
        assert future.result().status_code == 200


def test_reranker_diagnostic_length_does_not_invalidate_evidence():
    from finrag.retrieval.rerank import validate_grades

    text = json.dumps({"scores": [{"i": 0, "s": 4, "n": ["n1"], "l": [[1, 1]], "r": "x" * 1000}]})
    result = validate_grades(text, [{"chunk_id": "a", "lines": ["fact"]}], {"n1"})
    assert result["a"]["s"] == 4 and result["a"]["l"] == [(1, 1)] and len(result["a"]["r"]) == 120
    with pytest.raises(PlanRejected):
        validate_grades(text, [{"chunk_id": "a", "lines": []}], {"n1"})


def test_hybrid_replaces_variant_preserves_jobs_scope_and_k():
    from finrag.retrieval.lexical import replace_second_variants

    cat = Catalog([filing()])
    cfg = PipelineConfig(fts_weight=0)
    base = plan(
        tasks=[
            Task(
                id="a",
                need_ids=["n1"],
                tickers=["ACME"],
                dense_queries=["sales", "income"],
                keywords=["revenue"],
            )
        ]
    )
    jobs = prepare_searches(base, cat, cfg)
    hybrid = replace_second_variants(jobs, base)
    assert len(jobs) == len(hybrid) == 2
    assert [j["method"] for j in hybrid] == ["dense", "fts"]
    assert hybrid[1]["query"] == "revenue"
    assert [(j["documents"], j["k"]) for j in jobs] == [(j["documents"], j["k"]) for j in hybrid]
    assert jobs[1]["method"] == "dense"  # no mutation of the frozen control


def test_objective_compiler_allocates_alternatives_without_exceeding_sql():
    from finrag.agent.regroup import ObjectiveTask, compile_tasks

    cat = Catalog([filing("ACME"), filing("OTHER")])
    cfg = PipelineConfig(fts_weight=0)
    original = plan(
        ("ACME", "OTHER"),
        tasks=[
            Task(
                id="old",
                need_ids=["n1"],
                tickers=["ACME", "OTHER"],
                dense_queries=["sales", "income"],
                keywords=["revenue"],
            )
        ],
    )
    objective = ObjectiveTask(
        id="x",
        evidence_objective="annual income statement revenue",
        need_ids=["n1"],
        tickers=["ACME", "OTHER"],
        query="net sales statement",
        alternative_query="total revenue row",
        keywords=["revenue"],
    )
    revised = compile_tasks([objective], original, cat, cfg)
    assert (
        len(prepare_searches(revised, cat, cfg)) == len(prepare_searches(original, cat, cfg)) == 4
    )
    assert revised.tasks[0].dense_queries == ["net sales statement", "total revenue row"]


def test_liveness_and_readiness_do_not_call_models_or_leak_failures(monkeypatch):
    from contextlib import contextmanager

    from finrag.serving import readiness

    @contextmanager
    def stub(config, *, models):
        assert models is False
        yield object(), None, None, None

    def fail(*args, **kwargs):
        raise RuntimeError("private failure / password")

    monkeypatch.setattr(readiness, "resources", stub)
    monkeypatch.setattr(readiness, "credentials_configured", lambda provider: True)
    monkeypatch.setattr(readiness, "check_budget", lambda _: True)
    monkeypatch.setattr(readiness, "check_index", lambda _, financial: {"published_index": True})
    with TestClient(create_app(ServingConfig())) as client:
        assert client.get("/readyz").status_code == 200
        monkeypatch.setattr(readiness, "check_budget", fail)
        monkeypatch.setattr(readiness, "resources", fail)
        monkeypatch.setattr(readiness, "credentials_configured", fail)
        assert client.get("/livez").json() == {"status": "alive"}
        response = client.get("/readyz")
        assert response.status_code == 503 and "private failure" not in response.text
        assert response.json()["checks"] == {
            "graph": True, "credentials_configured": False, "request_headroom": False,
            "publication_store": False,
        }


def test_readiness_charges_nothing_and_keeps_reservations(tmp_path, monkeypatch):
    from finrag.providers.llm import Budget
    from finrag.serving import readiness

    monkeypatch.setattr(readiness, "ROOT", tmp_path)
    ledger = tmp_path / "data/cache/baseline/budget.jsonl"
    cfg = ServingConfig(stop_usd=1)
    assert not readiness.check_budget(cfg)
    assert not ledger.exists()
    budget = Budget(ledger, stop_usd=1)
    monkeypatch.setattr(readiness, "shared_budget", lambda _: budget)
    budget.reserve(".80", "test", "offline")
    assert readiness.check_budget(cfg)
    budget.reserve(".06", "test", "offline")
    snapshot = ledger.read_bytes()
    assert not readiness.check_budget(cfg)
    assert ledger.read_bytes() == snapshot


def test_explicit_browser_authorization_is_separate_from_profiles_and_jobs(tmp_path, monkeypatch):
    from decimal import Decimal

    from finrag.serving import resources as serving

    monkeypatch.setattr(serving, "ROOT", tmp_path)
    profile = ServingConfig(stop_usd=4)
    variable = "FINRAG_SERVING_PROJECT_LIMIT_USD"
    monkeypatch.delenv(variable, raising=False)
    assert serving.shared_budget(serving.browser_config(profile)).stop == 4
    (tmp_path / ".env").write_text(variable + "=9.50\n")
    local = serving.browser_config(profile)
    assert local.model_dump() == profile.model_dump()
    assert local.run_policy.max_request_usd == Decimal(".15")
    assert serving.shared_budget(local).stop == Decimal("9.50")
    assert serving.shared_budget(profile).stop == 4
    for invalid in ["", "NaN", "Infinity", "-4", "wrong"]:
        monkeypatch.setenv(variable, invalid)
        with pytest.raises(ValueError, match="invalid_browser_limit"):
            serving.browser_config(profile)


def test_read_only_snapshot_bounded_lock_retry(tmp_path, monkeypatch):
    import fcntl

    path = tmp_path / "ledger"
    path.touch()
    budget = Budget(path)
    with path.open("a") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError):
            budget.snapshot(read_only=True)
        monkeypatch.setattr("finrag.providers.llm.time.sleep", lambda _: fcntl.flock(writer, fcntl.LOCK_UN))
        assert Decimal(budget.snapshot(read_only=True)["known_peak_list_cost_usd"]) == 0
    assert not path.read_bytes()


def test_account_budgets_track_historical_spend_holds_and_batch_caps(tmp_path):
    from finrag.providers.llm import BudgetExceeded, budget_scope

    path = tmp_path / "ledger"
    legacy = Budget(path)
    legacy.reserve(".2", "deepseek", "pending")
    legacy.settle(legacy.reserve(".3", "openai", "test"), ".25", {})
    legacy.settle(legacy.reserve(".1", "voyage", "test"), ".05", {})
    first = Budget(path, "1", account="deepseek")
    second = Budget(path, "1", account="openai")
    assert Decimal(first.snapshot()["unresolved_reserved_usd"]) == Decimal(".2")
    assert Decimal(second.snapshot()["known_peak_list_cost_usd"]) == Decimal(".25")
    with pytest.raises(ProviderFailure, match="provider_budget_mismatch"):
        first.reserve(".1", "openai", "test")
    with budget_scope("trial", ".5"):
        second.settle(second.reserve(".3", "voyage", "test"), ".2", {})
        with pytest.raises(BudgetExceeded):
            first.reserve(".4", "deepseek", "test")
    assert Decimal(first.snapshot()["known_peak_list_cost_usd"]) == Decimal(".05")
    assert Decimal(second.snapshot()["known_peak_list_cost_usd"]) == Decimal(".45")
    assert Decimal(legacy.snapshot()["known_peak_list_cost_usd"]) == Decimal(".50")
    with pytest.raises(BudgetExceeded):
        second.reserve(".6", "openai", "test")
    first.reserve(".6", "deepseek", "test")
    with pytest.raises(BudgetExceeded):
        first.reserve(".2", "deepseek", "test")


def test_browser_rejects_ambiguous_account_selection(tmp_path, monkeypatch):
    from finrag.serving import resources as serving

    monkeypatch.setattr(serving, "ROOT", tmp_path)
    monkeypatch.delenv("FINRAG_SERVING_PROJECT_LIMIT_USD", raising=False)
    monkeypatch.setenv("FINRAG_SERVING_DEEPSEEK_LIMIT_USD", "9")
    local = serving.browser_config(ServingConfig())
    assert serving.shared_budget(local).account == "deepseek"
    assert serving.shared_budget(local).stop == 9
    monkeypatch.setenv("FINRAG_SERVING_PROJECT_LIMIT_USD", "2")
    with pytest.raises(ValueError, match="conflicting_browser_limits"):
        serving.browser_config(ServingConfig())


@pytest.mark.parametrize("change", ["empty", "malformed", "duplicate", "duplicate_accession", "no_hash", "missing"])
def test_release_manifest_requires_distinct_verifiable_inputs(tmp_path, change):
    from finrag.serving.errors import ServingError
    from finrag.serving.publication_audit import expected_filings

    row = {
        "id": "report", "ticker": "TEST", "cik": 1, "fiscal_year": 2025, "form": "10-K",
        "accession": "accession", "period_end": "2025-12-31", "filed_at": "2026-01-11",
        "source_url": "https://example.test", "sha256": "f" * 64,
    }
    first, second = tmp_path / "release.jsonl", tmp_path / "extension.jsonl"
    first.write_text(json.dumps(row))
    if change != "missing":
        second.write_text({
            "empty": "",
            "malformed": "{",
            "duplicate": json.dumps({**row, "accession": "other"}),
            "duplicate_accession": json.dumps({**row, "id": "other"}),
            "no_hash": json.dumps({**row, "id": "other", "accession": "other", "sha256": None}),
        }[change])
    with pytest.raises(ServingError):
        expected_filings([first, second])


@pytest.mark.parametrize(("options", "mode"), [
    ([], "evidence"), (["--conversation-live"], "evidence"),
    (["--financial-workflow", "supervisor"], "evidence"),
    (["--financial-workflow", "evidence"], "evidence"),
    (["--financial-workflow", "direct"], "direct"),
])
def test_live_demo_defaults_to_evidence_and_keeps_direct_available(monkeypatch, tmp_path, options, mode):
    import sys
    from types import SimpleNamespace

    import uvicorn

    from finrag.serving import cli, resources

    monkeypatch.setattr(resources, "ROOT", tmp_path)
    monkeypatch.delenv("FINRAG_SERVING_PROJECT_LIMIT_USD", raising=False)
    monkeypatch.setenv("FINRAG_SERVING_OPENAI_LIMIT_USD", "3")
    monkeypatch.setenv("FINRAG_SERVING_DEEPSEEK_LIMIT_USD", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "mock")
    monkeypatch.setattr(cli, "settings", lambda: SimpleNamespace(
        database_url=SimpleNamespace(get_secret_value=lambda: "unused")))
    monkeypatch.setattr(sys, "argv", ["fr-rag-serve", "serve", *options])
    seen = {}

    def inspect(app, **kwargs):
        assert kwargs["host"] == "127.0.0.1"
        seen.update(TestClient(app).get("/conversations/config").json())

    monkeypatch.setattr(uvicorn, "run", inspect)
    cli.main()
    assert seen["paid_calls_enabled"]
    assert seen["workflow"] == {"architecture": "supervisor", "synthesis": mode, "memory": "window",
                                    "planning": "bounded", "chat": "terra"}
    config = resources.browser_config(ServingConfig(), direct=True)
    assert config._browser_limit == 3 and config._browser_account == "openai"
    assert resources._chat_settings(config._browser_chat)[0].model == "gpt-5.6-terra"
    assert resources.browser_config(ServingConfig())._browser_chat == "deepseek"


def test_direct_trace_code_references():
    from finrag.serving.code_view import code_view

    for stage in ("understand", "assign", "resolve_scope", "verify_selection", "supervisor_review",
                  "financial_data", "financial_research", "supervisor", "supervisor_synthesis", "financial_join",
                  "supervisor_evidence_write", "supervisor_research_answer"):
        assert code_view(stage)["snippets"]
