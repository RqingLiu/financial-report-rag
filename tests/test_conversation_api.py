"""Real disposable PostgreSQL + in-process localhost HTTP. No paid provider call."""

import json
import os
from contextlib import contextmanager
from datetime import date
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from test_agent_graph import setup_receipts
from test_conversation_planning import intent, receipt

from finrag.agent.conversation_mock import SCENARIOS
from finrag.agent.state import TurnInput, TurnResult
from finrag.core.config import settings
from finrag.serving.api import create_app
from finrag.serving.config import ServingConfig
from finrag.serving.conversation_api import live_factory, offline_factory
from finrag.serving.conversations import ConversationRepository

pytestmark = pytest.mark.skipif(
    os.getenv("FINRAG_CONVERSATION_INTEGRATION") != "1",
    reason="opt-in disposable PostgreSQL conversation API",
)


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    from finrag.providers.llm import PaidClient

    def forbidden(*args, **kwargs):
        pytest.fail("paid provider requested")

    monkeypatch.setattr(PaidClient, "post", forbidden)
    dsn = settings().database_url.get_secret_value()
    repo = ConversationRepository(dsn, "finrag_conversations_t" + uuid4().hex)
    repo.setup()
    factory = offline_factory(dsn, tmp_path / "traces", repo.schema)
    app = create_app(ServingConfig(), conversation_factory=factory)
    try:
        with TestClient(app) as client:
            yield client, repo, app, factory
    finally:
        repo.connection.execute(
            sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(repo.schema))
        )
        repo.close()


def create(client, cutoff="2026-11-16"):
    r = client.post("/conversations", json={"as_of": cutoff})
    assert r.status_code == 200
    return r.json()


def payload(c, scenario, *, clarification=None):
    return {
        "client_key": uuid4().hex,
        "expected_revision": c["revision"],
        "raw_message": scenario["message"],
        "scope_patch": scenario["scope_patch"],
        "interaction": "topic_switch"
        if scenario["kind"] == "unsupported"
        else "format"
        if scenario["kind"] == "format"
        else "message",
        "clarification_id": clarification,
    }


def send(client, c, data):
    response = client.post(f"/conversations/{c['id']}/turns/stream", json=data)
    assert response.status_code == 200, response.text
    events = [
        (block.splitlines()[0][7:], json.loads(block.split("data: ", 1)[1]))
        for block in response.text.strip().split("\n\n")
        if "data: " in block
    ]
    assert events[0][0] == "accepted" and events[-1][0] == "result"
    result = events[-1][1]
    assert events[0][1]["turn_id"] == result["turn"]["id"]
    return result, events


def test_live_service_reads_persisted_history_and_records_real_graph(
    fixture, monkeypatch, tmp_path
):
    _, repo, _, _ = fixture
    _, store, answer_model = setup_receipts(monkeypatch, tmp_path)
    clip = ServingConfig()
    seen = []

    class Model(answer_model):
        def generate(self, messages, **kwargs):
            if kwargs["purpose"] != "query_planning":
                return super().generate(messages, **kwargs)
            wire = json.loads(messages[1]["content"])
            user = wire["request"]["question"]
            previous = wire["conversation"]["recent_users"]
            seen.append(previous)
            response = receipt(
                [("ACME", [2025])],
                intent(
                    "ACME FY2025 revenue",
                    ["ACME"],
                    [2025],
                    history_source_turn_ids=[p["turn_id"] for p in previous],
                ),
                user,
            )
            response.research.as_of = date.fromisoformat(wire["request"]["as_of"])
            return {"answer": response.model_dump_json(), "finish_reason": "stop"}

    @contextmanager
    def offline_resources(config):
        yield store, Model(), None, None

    monkeypatch.setattr("finrag.serving.conversation_api.resources", offline_resources)
    factory = live_factory(
        settings().database_url.get_secret_value(), tmp_path / "live", clip, repo.schema
    )
    with TestClient(
        create_app(clip, conversation_factory=factory, conversation_live=True)
    ) as client:
        assert client.get("/conversations/config").json()["paid_calls_enabled"]
        assert client.get("/single").status_code == 200
        c = create(client, cutoff="2026-10-11")
        a, _ = send(
            client,
            c,
            payload(c, {"message": "ACME FY2025 revenue", "kind": "research", "scope_patch": {}}),
        )
        assert a["turn"]["result"]["outcome"] == "answered"
        c = a["conversation"]
        b, _ = send(
            client,
            c,
            payload(c, {"message": "And in dollars?", "kind": "research", "scope_patch": {}}),
        )
        assert b["turn"]["result"]["outcome"] == "answered"
        assert seen == [[], [{"turn_id": a["turn"]["id"], "question": "ACME FY2025 revenue"}]]
        trace = b["trace"]
        prepared = next(s for s in trace["stages"] if s["name"] == "conversation_prepare")
        assert prepared["outputs"]["planning_context"]["recent_users"] == seen[1]
        assert trace["agent"]["transitions"] and trace["generation"]["answer"]
        assert b["turn"]["result"]["usage"]["provider_calls"] == 0
        saved = client.get(f"/conversations/{c['id']}/turns/{b['turn']['id']}").json()
        assert saved["trace"]["generation"]["answer"] == trace["generation"]["answer"]
        assert len(seen) == 2


def test_four_turns_recovery_evidence_reuse_incremental_and_read_only_replay(fixture):
    client, _repo, _app, factory = fixture
    c = create(client)
    assert "HttpOnly" in client.cookies.__str__() or client.cookies.get("finrag_local_conversation")
    a, _events = send(client, c, payload(c, SCENARIOS[0]))
    c = a["conversation"]
    assert c["pending"] and a["turn"]["result"]["outcome"] == "clarification_required"
    assert not a["turn"]["result"]["search_queries"]
    b, _ = send(client, c, payload(c, SCENARIOS[1], clarification=c["pending"]["id"]))
    c = b["conversation"]
    assert c["pending"] is None and len(b["turn"]["result"]["evidence"]) == 1
    original = b["turn"]["id"]
    d, _ = send(client, c, payload(c, SCENARIOS[2]))
    c = d["conversation"]
    assert d["turn"]["result"]["search_queries"] == []
    assert d["turn"]["result"]["citation_map"]["E1"]["source_turn_id"] == original
    assert any(s["name"] == "mock_retrieve" and s["skipped"] for s in d["trace"]["stages"])
    p = payload(c, SCENARIOS[3])
    e, _events = send(client, c, p)
    before_retrieve = next(
        s for s in e["trace"]["stages"] if s["name"] == "validate_reused_evidence"
    )
    assert len(before_retrieve["outputs"]["checks"]) == before_retrieve["outputs"]["accepted"] == 1
    assert before_retrieve["outputs"]["checks"][0]["source_turn_id"] == original
    r = e["turn"]["result"]
    assert len(r["search_queries"]) == 1 and "2025" in r["search_queries"][0]
    assert len(r["evidence"]) == 2 and set(r["citation_map"]) == {"E1", "E2"}
    assert r["usage"]["provider_calls"] == 0 and r["usage"]["paid_known_usd"] == "0"
    assert all(
        s.get("source", {}).get("path", "").startswith("src/finrag/") for s in e["trace"]["stages"]
    )
    assert "owner_id" not in json.dumps(e)
    # Idempotent POST, GET reload/replay and a new app process context never execute again.
    duplicate, _ = send(client, c, p)
    assert duplicate["turn"]["id"] == e["turn"]["id"]
    saved_revision = e["conversation"]["revision"]
    for _ in range(3):
        assert (
            client.get(f"/conversations/{c['id']}").json()["conversation"]["revision"]
            == saved_revision
        )
        assert client.get(f"/conversations/{c['id']}/turns/{original}").status_code == 200
    with TestClient(create_app(ServingConfig(), conversation_factory=factory)) as second:
        second.cookies.update(client.cookies)
        restored = second.get(f"/conversations/{c['id']}").json()
        assert restored["conversation"]["revision"] == 4 and len(restored["turns"]) == 4
        assert second.get(f"/conversations/{c['id']}/turns/{original}").json()["trace"]["stages"]


def test_stale_clarification_corrections_and_topic_switch(fixture):
    client, *_ = fixture
    c = create(client)
    a, _ = send(client, c, payload(c, SCENARIOS[0]))
    c = a["conversation"]
    old_pending = c["pending"]["id"]
    b, _ = send(client, c, payload(c, SCENARIOS[1], clarification=old_pending))
    c = b["conversation"]
    stale = client.post(
        f"/conversations/{c['id']}/turns/stream",
        json=payload(c, SCENARIOS[1], clarification=old_pending),
    )
    assert stale.status_code == 409 and stale.json()["detail"] == "stale_clarification"
    corrected, _ = send(client, c, payload(c, SCENARIOS[4]))
    c = corrected["conversation"]
    assert c["scope"]["report_years"] == [2025]
    assert any(
        e["reason"] == "report_year_out_of_scope"
        for e in corrected["turn"]["result"]["evidence_checks"]
    )
    switched, _ = send(client, c, payload(c, SCENARIOS[5]))
    assert switched["conversation"]["pending"] is None
    assert switched["turn"]["result"]["outcome"] == "insufficient_evidence"
    assert switched["turn"]["result"]["search_queries"] == []


def test_owner_isolation_body_limits_early_conflicts_and_no_paid_endpoint(fixture):
    client, repo, app, _factory = fixture
    c = create(client)
    a, _ = send(client, c, payload(c, SCENARIOS[1]))
    with TestClient(app) as other:
        create(other)
        assert other.get(f"/conversations/{c['id']}").status_code == 404
        assert other.get(f"/conversations/{c['id']}/turns/{a['turn']['id']}").status_code == 404
        assert (
            other.post(f"/conversations/{c['id']}/turns/{a['turn']['id']}/cancel").status_code
            == 404
        )
    assert client.post("/query", json={}).status_code == 403
    assert client.post("/query/stream", json={}).status_code == 403
    assert client.post("/conversations", content=b"x" * 100001).status_code == 413
    assert (
        client.post(
            "/conversations", json={}, headers={"origin": "https://evil.example"}
        ).status_code
        == 403
    )
    assert (
        client.post("/conversations", json={"as_of": "2026-11-16", "owner_id": "spoof"}).status_code
        == 422
    )
    assert client.get(f"/conversations/{c['id']}?limit=101").status_code == 422
    stale = client.post(f"/conversations/{c['id']}/turns/stream", json=payload(c, SCENARIOS[3]))
    assert stale.status_code == 409
    app.state.admission.acquire()
    app.state.admission.acquire()
    try:
        before = repo.connection.execute("SELECT count(*) AS n FROM conversation_turns").fetchone()[
            "n"
        ]
        r = client.post(
            f"/conversations/{c['id']}/turns/stream", json=payload(a["conversation"], SCENARIOS[3])
        )
        assert r.status_code == 429
        assert (
            repo.connection.execute("SELECT count(*) AS n FROM conversation_turns").fetchone()["n"]
            == before
        )
    finally:
        app.state.admission.slots.release()
        app.state.admission.slots.release()


def test_source_reuse_cannot_cross_conversation_and_early_cutoff(fixture):
    client, repo, *_ = fixture
    c = create(client)
    a, _ = send(client, c, payload(c, SCENARIOS[1]))
    from finrag.core.files import digest

    who = digest(client.cookies.get("finrag_local_conversation"))
    other = repo.create(who, "2026-11-16")
    turn, token = repo.admit(
        other.id, who, TurnInput(client_key="k", expected_revision=0, raw_message="fixture")
    )
    with pytest.raises(ValueError, match="foreign_evidence"):
        repo.complete(
            other.id,
            who,
            turn.id,
            token,
            TurnResult(outcome="answered", evidence=a["turn"]["result"]["evidence"]),
        )
    historical = create(client, "2024-01-01")
    b, _ = send(client, historical, payload(historical, SCENARIOS[1]))
    assert b["turn"]["result"]["outcome"] == "insufficient_evidence"
    assert b["turn"]["result"]["evidence_checks"][0]["reason"] == "after_cutoff"


def test_running_duplicate_conflict_and_cancel_share_the_original_worker(fixture, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from finrag.agent.conversation_mock import MockConversationPolicy

    client, _repo, app, _ = fixture
    c = create(client)
    entered, release, calls = Event(), Event(), []
    original = MockConversationPolicy.__call__

    def blocked(self, *args):
        calls.append(1)
        entered.set()
        assert release.wait(5)
        return original(self, *args)

    monkeypatch.setattr(MockConversationPolicy, "__call__", blocked)
    data = payload(c, SCENARIOS[1])
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(send, client, c, data)
        try:
            assert entered.wait(5)
            running, _ = send(client, c, data)
            assert running["turn"]["status"] == "running" and calls == [1]
            conflict = client.post(
                f"/conversations/{c['id']}/turns/stream", json=payload(c, SCENARIOS[1])
            )
            assert conflict.status_code == 409
            tid = running["turn"]["id"]
            assert (
                client.post(f"/conversations/{c['id']}/turns/{tid}/cancel").json()["status"]
                == "cancellation_requested"
            )
        finally:
            release.set()
        final, _ = future.result(timeout=5)
    assert final["turn"]["id"] == tid
    assert (
        final["turn"]["result"]["outcome"] == "cancelled" and not final["turn"]["result"]["answer"]
    )
    assert app.state.admission.slots._value == 2


def test_disconnect_requests_cancel_but_keeps_admission_until_worker_drains(fixture, monkeypatch):
    import asyncio
    from threading import Event

    from starlette.requests import Request

    from finrag.agent.conversation_mock import MockConversationPolicy

    client, _repo, app, _ = fixture
    c = create(client)
    entered, release = Event(), Event()
    original = MockConversationPolicy.__call__

    def blocked(self, *args):
        entered.set()
        assert release.wait(5)
        return original(self, *args)

    monkeypatch.setattr(MockConversationPolicy, "__call__", blocked)
    route = next(
        r for r in app.routes if getattr(r, "path", "") == "/conversations/{cid}/turns/stream"
    )
    cookie = client.cookies.get("finrag_local_conversation")
    request = Request(
        {"type": "http", "headers": [(b"cookie", f"finrag_local_conversation={cookie}".encode())]}
    )

    async def exercise():
        response = await route.endpoint(c["id"], TurnInput(**payload(c, SCENARIOS[1])), request)
        iterator = response.body_iterator
        first = await anext(iterator)
        tid = json.loads(first.split("data: ")[1])["turn_id"]
        assert await asyncio.to_thread(entered.wait, 5)
        await iterator.aclose()
        assert app.state.cancellations[tid].is_set()
        assert app.state.admission.slots._value == 1
        release.set()
        await asyncio.gather(*list(app.state.workers))
        assert app.state.admission.slots._value == 2

    try:
        asyncio.run(exercise())
    finally:
        release.set()


def test_topic_switch_abandons_pending_and_old_confirmation_stays_rejected(fixture):
    client, *_ = fixture
    c = create(client)
    a, _ = send(client, c, payload(c, SCENARIOS[0]))
    c = a["conversation"]
    previous = c["pending"]["id"]
    b, _ = send(client, c, payload(c, SCENARIOS[5]))
    c = b["conversation"]
    assert c["pending"] is None
    stale = client.post(
        f"/conversations/{c['id']}/turns/stream",
        json=payload(c, SCENARIOS[1], clarification=previous),
    )
    assert stale.status_code == 409
    restored = client.get(f"/conversations/{c['id']}?limit=1").json()
    assert (
        len(restored["turns"]) == 1
        and restored["turns"][0]["input"]["raw_message"] == SCENARIOS[0]["message"]
    )
    second_page = client.get(f"/conversations/{c['id']}?after=1&limit=1").json()
    assert second_page["turns"][0]["sequence"] == 2
