"""Real disposable PostgreSQL + in-process localhost HTTP. No paid provider call."""

import json
import os
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from test_agent_graph import setup_receipts
from test_conversation_planning import intent, receipt
from test_conversation_presentation import previous_turn
from test_planning import filing

from finrag.agent.conversation_mock import SCENARIOS
from finrag.agent.planner import Catalog
from finrag.agent.policy import RunPolicy, current_control
from finrag.agent.state import TurnInput, TurnResult
from finrag.core.config import settings
from finrag.core.files import digest
from finrag.core.models import Block
from finrag.evaluation import conversation_memory_run
from finrag.evaluation.conversation_memory_acceptance import (
    DATASET,
    capture_observations,
    observe_schedule,
    runtime_inputs,
)
from finrag.evaluation.conversation_memory_run import run_pair
from finrag.providers.llm import Budget
from finrag.serving.api import create_app
from finrag.serving.config import ServingConfig
from finrag.serving.conversation_api import COOKIE, live_factory, offline_factory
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


def test_live_presentation_uses_a_committed_source_and_emits_trace(fixture, monkeypatch, tmp_path):
    _, repo, _, _ = fixture
    cfg = ServingConfig(presentation_reuse=True)
    _, prior, followup, store = previous_turn()

    class Model:
        def generate(self, _messages, **kwargs):
            assert kwargs["purpose"] == "select_presentation_rows"
            return {"answer": '{"rows":[1,2]}', "finish_reason": "stop"}

    @contextmanager
    def offline_resources(_config):
        yield store, Model(), None, None

    monkeypatch.setattr("finrag.serving.conversation_api.resources", offline_resources)
    factory = live_factory(
        settings().database_url.get_secret_value(), tmp_path / "presentation_traces", cfg, repo.schema
    )
    app = create_app(cfg, conversation_factory=factory, conversation_live=True)
    with TestClient(app) as client:
        conversation = create(client, cutoff="2026-03-01")
        owner = digest(client.cookies[COOKIE])
        seeded, token = repo.admit(conversation["id"], owner, prior.input)
        repo.complete(conversation["id"], owner, seeded.id, token, prior.result)
        conversation["revision"] = 1
        result, _ = send(client, conversation, followup.input.model_dump(mode="json"))

    assert result["turn"]["result"]["route"] == "transform"
    assert result["turn"]["result"]["citation_map"]["E1"]["source_turn_id"] == seeded.id
    assert "| Alpha was 100. | [E1] |" in result["turn"]["result"]["answer"]
    names = [stage["name"] for stage in result["trace"]["stages"]]
    assert "presentation_reuse" in names and "query_plan" not in names and "retrieve" not in names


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
        first = payload(c, {"message": "ACME FY2025 revenue", "kind": "research", "scope_patch": {}})
        first["client_key"] = "EVAL.T01"
        a, _ = send(
            client,
            c,
            first,
        )
        assert a["turn"]["result"]["outcome"] == "answered"
        c = a["conversation"]
        followup = payload(c, {"message": "And in dollars?", "kind": "research", "scope_patch": {}})
        followup["client_key"] = "EVAL.T02"
        b, _ = send(
            client,
            c,
            followup,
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
        schedule = [{"dialogue_id": "EVAL", "turns": [
            {"turn_id": first["client_key"], "message": first["raw_message"]},
            {"turn_id": followup["client_key"], "message": followup["raw_message"]},
        ]}]
        observations = capture_observations(schedule, [a, saved])
        assert observations[1]["source_turn_ids"] == ["EVAL.T01"]
        assert observations[1]["as_of"] == "2026-10-11"
        assert observations[1]["baseline_before"] == observations[0]["baseline_after"]
        assert observations[1]["evidence"] == trace["runtime_evidence"]
        assert observations[1]["usage"]["provider_calls"] == 0

        # An input visible in the rolling window doesn't establish that it was used.
        saved["turn"]["result"]["resolved_intent"]["history_source_turn_ids"].clear()
        ignored = capture_observations(schedule, [a, saved])
        assert a["turn"]["id"] in saved["turn"]["result"]["source_turn_ids"]
        assert ignored[1]["source_turn_ids"] == []

        saved["trace"]["inputs"]["turn_id"] = a["turn"]["id"]
        with pytest.raises(ValueError, match="turn and trace identities differ"):
            capture_observations(schedule, [a, saved])

        c = b["conversation"]
        historical, _ = send(client, c, payload(c, {
            "message": "只查截至 2026-09-30 已经公开的材料，ACME FY2025 revenue",
            "kind": "research", "scope_patch": {},
        }))
        assert historical["turn"]["result"]["disclosure_as_of"] == "2026-09-30"
        c = historical["conversation"]
        continuing, _ = send(client, c, payload(c, {
            "message": "沿用上轮的披露截止日，ACME FY2025 revenue",
            "kind": "research", "scope_patch": {},
        }))
        cutoff = continuing["trace"]["conversation_cutoff"]
        assert cutoff["effective_as_of"] == "2026-09-30"
        assert cutoff["source_turn_id"] == historical["turn"]["id"]
        assert continuing["conversation"]["default_as_of"] == "2026-10-11"
        assert continuing["conversation"]["scope"]["as_of"] is None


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


@pytest.mark.parametrize(("mode", "fault", "outcome"), [
    ("window", None, "clarification_required"),
    ("summary", None, "answered"),
    ("summary", "invented_quote", "clarification_required"),
    ("summary", "unused_anchor", "clarification_required"),
])
def test_opt_in_history_reaches_cited_research_only_with_a_verified_anchor(
    fixture, monkeypatch, tmp_path, mode, fault, outcome,
):
    _, repo, _, _ = fixture
    _, store, answer_model = setup_receipts(monkeypatch, tmp_path)
    cfg = ServingConfig()
    calls = []
    quote = "When we say ACME revenue, use the reported net amount."

    class Model(answer_model):
        def generate(self, messages, **kwargs):
            purpose = kwargs["purpose"]
            calls.append(purpose)
            body = json.loads(messages[1]["content"])
            if purpose == "conversation_history_route":
                assert quote not in messages[1]["content"]
                out = {
                    "action": "history", "need": {
                        "field": "metric", "ticker": "ACME", "topic": "net revenue",
                    },
                }
            elif purpose == "conversation_history_summary":
                assert body["turns"] == [{"id": sources[0], "quote": quote}]
                out = {
                    "through_sequence": 1, "anchors": [{
                        "turn_id": sources[0], "ticker": "ACME", "topic": "net revenue",
                        "field": "metric",
                        "excerpt": quote + " invented" if fault == "invented_quote" else quote,
                    }],
                }
            elif purpose == "query_planning":
                assert body["conversation"]["archived_user"] == {
                    "turn_id": sources[0], "question": quote,
                }
                answer = receipt(
                    [("ACME", [2025])],
                    intent(
                        "ACME FY2025 revenue", ["ACME"], [2025],
                        history_source_turn_ids=[] if fault == "unused_anchor" else [sources[0]],
                    ),
                    body["request"]["question"],
                )
                answer.research.as_of = date.fromisoformat(body["request"]["as_of"])
                out = answer.model_dump(mode="json")
            else:
                return super().generate(messages, **kwargs)
            return {"answer": json.dumps(out), "finish_reason": "stop"}

    @contextmanager
    def fixed_resources(_config):
        yield store, Model(), None, None

    monkeypatch.setattr("finrag.serving.conversation_api.resources", fixed_resources)
    factory = live_factory(
        settings().database_url.get_secret_value(), tmp_path / "memory", cfg, repo.schema,
        memory_policy=mode,
    )
    with TestClient(create_app(cfg, conversation_factory=factory, conversation_live=True)) as client:
        c = create(client, cutoff="2026-10-11")
        owner = digest(client.cookies[COOKIE])
        sources = []
        for n, message in enumerate((quote, "Another subject.", "Still another subject.")):
            turn, lease = repo.admit(c["id"], owner, TurnInput(
                client_key=f"prefix-{n}", expected_revision=n, raw_message=message,
            ))
            repo.complete(c["id"], owner, turn.id, lease, TurnResult(outcome="answered"))
            sources.append(turn.id)
        c["revision"] = len(sources)
        snapshot, _ = send(client, c, payload(c, {
            "message": "按开头讨论过的口径查 ACME FY2025 revenue",
            "kind": "research", "scope_patch": {},
        }))
    result = snapshot["turn"]["result"]
    assert result["outcome"] == outcome
    assert result["usage"]["provider_calls"] == 0
    assert calls.count("conversation_history_route") == 1
    assert calls.count("conversation_history_summary") == (1 if mode == "summary" else 0)
    if outcome == "answered":
        assert result["resolved_intent"]["history_source_turn_ids"] == [sources[0]]
        assert snapshot["trace"]["runtime_evidence"]
    else:
        assert calls.count("query_planning") == (2 if fault == "unused_anchor" else 0)
        assert not snapshot["trace"].get("search_records")


def test_opt_in_baselines_commit_disambiguate_resume_and_preserve_defaults(
    fixture, monkeypatch, tmp_path,
):
    _, repo, _, _ = fixture
    _, store, answer_model = setup_receipts(monkeypatch, tmp_path)
    cfg = ServingConfig()
    documents = [
        filing(ticker, year, f"{year + 1}-02-01").model_copy(update={
            "sha256": digest(f"{ticker}-{year}"), "period_end": f"{year}-12-31",
        })
        for ticker, year in (("ACME", 2024), ("ACME", 2025), ("BRAVO", 2024))
    ]
    store.catalog = lambda: Catalog(documents)
    blocks = {}
    for doc in documents:
        lines = [
            "Consolidated Statements of Operations", "(In millions of U.S. dollars)",
            f"Year ended | December 31, {doc.fiscal_year}\nRevenue | $ | {165 if doc.fiscal_year == 2025 else 125}",
        ]
        for i, (kind, body) in enumerate(zip(("heading", "text", "table"), lines, strict=True)):
            b = Block(
                id=f"{doc.id}-{i}", document_id=doc.id, ordinal=i, kind=kind, section="Item 8",
                text=body, start=1000 * i, end=1000 * i + len(body), locator={},
            )
            blocks[b.id] = {"payload": b.model_dump()}
    store.publication = lambda doc_id: {"signature": digest(doc_id)}
    store.block_payloads = lambda ids: [blocks[identity] for identity in ids]
    store.source_statement_blocks = lambda doc_id, _: store.block_payloads(
        [f"{doc_id}-{i}" for i in range(3)]
    )
    planned = []

    class Model(answer_model):
        def generate(self, messages, **kwargs):
            if kwargs["purpose"] != "query_planning":
                assert kwargs["purpose"] != "conversation_history_summary"
                return super().generate(messages, **kwargs)
            body = json.loads(messages[1]["content"])
            context, request = body["conversation"], body["request"]
            planned.append(context)
            comparison = context["comparison"]
            origin = context.get("comparison_origin")
            if comparison:
                assert comparison["basis"]["ticker"] == "ACME"
                result = receipt(
                    [("ACME", [2024, 2025])],
                    intent(
                        "ACME FY2025 revenue", ["ACME"], [2024, 2025],
                        metric=comparison["basis"]["metric"], business_scope="consolidated",
                        comparison_source_turn_id=comparison["confirmed_in_turn_id"],
                        history_source_turn_ids=[origin["turn_id"]],
                    ),
                    request["question"], temporal_source="reading_context", temporal_quote="FY25",
                )
            else:
                result = receipt(
                    [("ACME", [2024, 2025])],
                    intent("ACME FY2025 revenue", ["ACME"], [2024, 2025]), request["question"],
                )
            result.research.as_of = date.fromisoformat(request["as_of"])
            return {"answer": result.model_dump_json(), "finish_reason": "stop"}

    @contextmanager
    def fixed_resources(_config):
        yield store, Model(), None, None

    monkeypatch.setattr("finrag.serving.conversation_api.resources", fixed_resources)
    factory = live_factory(
        settings().database_url.get_secret_value(), tmp_path / "baselines", cfg, repo.schema,
        memory_policy="summary",
    )
    with TestClient(create_app(cfg, conversation_factory=factory, conversation_live=True)) as client:
        c = create(client, cutoff="2026-10-11")

        def ask(question, clarification=None):
            nonlocal c
            response, _ = send(client, c, payload(c, {
                "message": question, "kind": "research", "scope_patch": {},
            }, clarification=clarification))
            c = response["conversation"]
            assert response["turn"]["result"]["usage"]["provider_calls"] == 0
            return response

        entry = ask("把 ACME FY24 合并收入存为「起点」，不要设默认。")
        assert "125 百万美元" in entry["turn"]["result"]["answer"]
        assert ask("BRAVO FY24 合并营收存成「起点」。")["turn"]["result"]["outcome"] == "answered"
        assert c["baseline_registry"]["defaults"] == {}
        previous = c["baseline_registry"]
        prompt = ask("按我保存的「起点」比，FY25 增幅是多少？")
        assert prompt["turn"]["result"]["outcome"] == "clarification_required"
        assert len(c["pending"]["baseline_options"]) == 2
        assert planned == []
        resume = ask("选 ACME 的版本，就这一次。", c["pending"]["id"])
        assert resume["turn"]["result"]["outcome"] == "answered"
        assert planned[-1]["comparison_origin"]["turn_id"] == prompt["turn"]["id"]
        assert c["baseline_registry"] == previous
        assert c["pending"] is None
        plans_before = len(planned)
        difference = ask("ACME 用保存的「起点」比，FY25 多多少？")
        result = difference["turn"]["result"]
        assert result["outcome"] == "answered" and "40 百万美元" in result["answer"]
        assert result["resolved_intent"]["comparison_source_turn_id"] == entry["turn"]["id"]
        assert len(difference["trace"]["runtime_evidence"]) == 2
        assert len(planned) == plans_before
        assert c["baseline_registry"] == previous

        future = ask("ACME 的合并收入以后用 FY25 当默认基准。")
        assert future["turn"]["result"]["outcome"] == "answered"
        old_default = next(iter(c["baseline_registry"]["defaults"].values()))
        historical = ask("只用截至 2025-12-31 已公开的材料。能用 ACME 的默认基准和 FY24 比吗？")
        assert historical["turn"]["result"]["outcome"] == "insufficient_evidence"
        assert historical["trace"]["runtime_evidence"] == []
        assert next(iter(c["baseline_registry"]["defaults"].values())) == old_default
        pinned = ask("ACME 这次临时用 FY24 作基准，FY25 多多少？")
        assert pinned["turn"]["result"]["outcome"] == "answered"
        assert planned[-1]["comparison"] is None
        assert next(iter(c["baseline_registry"]["defaults"].values())) == old_default

        replaced = ask("ACME 合并收入以后改用 FY24 当默认基准。")
        assert replaced["turn"]["result"]["outcome"] == "answered"
        registry = c["baseline_registry"]
        next_default = next(iter(registry["defaults"].values()))
        assert next_default != old_default
        assert registry["entries"][old_default]["superseded_by"] == next_default
        assert len(registry["entries"]) == 4

        ambiguous_past = ask(
            "只用截至 2025-01-31 已公开的材料。按我保存的「起点」比，FY25 增加多少？"
        )
        assert ambiguous_past["turn"]["result"]["outcome"] == "clarification_required"
        selected_past = ask("选 ACME 的版本。", c["pending"]["id"])
        assert selected_past["trace"]["conversation_cutoff"]["effective_as_of"] == "2025-01-31"
        assert selected_past["turn"]["result"]["outcome"] == "insufficient_evidence"
        assert selected_past["trace"]["runtime_evidence"] == []
        assert c["baseline_registry"] == registry


def test_acceptance_schedule_captures_committed_turns_without_providers(fixture):
    _, _, _, factory = fixture
    schedule = runtime_inputs(DATASET)
    snapshots = list(observe_schedule(factory, schedule))
    observations = capture_observations(schedule, snapshots)
    assert len(observations) == 24
    assert {s["turn"]["conversation_id"] for s in snapshots} == {
        snap["turn"]["conversation_id"] for snap in snapshots if snap["turn"]["sequence"] == 1
    }
    assert len({s["turn"]["conversation_id"] for s in snapshots}) == 4
    assert all(row["usage"]["provider_calls"] == 0 for row in observations)
    assert all(row["observation_mode"] == "offline_contract_fixture" for row in observations)


def test_acceptance_pair_alternates_and_isolates_both_arms(fixture, tmp_path):
    _, _, _, factory = fixture
    inputs = runtime_inputs(DATASET)
    budget = Budget(tmp_path / "fixture-budget.jsonl")
    output = tmp_path / "fixture-pair"
    report = run_pair(
        inputs, {"window": factory, "summary": factory}, budget, Decimal("0.01"),
        output, lambda: {"publication": "fixture"}, {}, fixture=True,
    )
    assert report["status"] == "completed"
    assert report["execution"] == "offline_fixture"
    assert [row["arm"] for row in report["order"]] == ["window", "summary", "summary", "window"] * 2
    assert {arm["captured"] for arm in report["artifacts"].values()} == {24}
    assert Decimal(report["budget_after"]["batch"]["known_usd"]) == 0
    sessions = []
    for arm in ("window", "summary"):
        records = [
            json.loads(line) for line in (output / f"{arm}-snapshots.jsonl").read_text().splitlines()
        ]
        sessions.append({item["conversation"]["id"] for item in records})
    assert len(sessions[0]) == len(sessions[1]) == 4
    assert sessions[0].isdisjoint(sessions[1])


def test_acceptance_pair_stops_at_shared_batch_cap_and_preserves_observations(
    fixture, tmp_path, monkeypatch,
):
    _, repo, _, _ = fixture
    _, store, answer_model = setup_receipts(monkeypatch, tmp_path)
    cfg = ServingConfig(run_policy=RunPolicy(answer_headroom_usd=Decimal(0)))
    budget = Budget(tmp_path / "capped-budget.jsonl")
    dispatches = []

    class SimulatedModel(answer_model):
        def generate(self, messages, **kwargs):
            purpose = kwargs["purpose"]
            reservation = budget.reserve("0.006", "deepseek", purpose)
            current_control().provider_started("deepseek", purpose)
            dispatches.append(purpose)
            budget.settle(reservation, "0.005", {"fixture": True})
            if purpose != "query_planning":
                return super().generate(messages, **kwargs)
            request = json.loads(messages[1]["content"])["request"]
            response = receipt(
                [("ACME", [2025])], intent("ACME FY2025 revenue", ["ACME"], [2025]),
                request["question"],
            )
            response.research.as_of = date.fromisoformat(request["as_of"])
            return {"answer": response.model_dump_json(), "finish_reason": "stop"}

    @contextmanager
    def fixtures(_config, *, operation_budget=None):
        assert operation_budget is budget
        yield store, SimulatedModel(), None, None

    monkeypatch.setattr("finrag.serving.conversation_api.resources", fixtures)
    output = tmp_path / "capped-run"
    factories = {
        arm: live_factory(
            settings().database_url.get_secret_value(), output / f"{arm}-traces", cfg, repo.schema,
            memory_policy=arm, operation_budget=budget,
        )
        for arm in ("window", "summary")
    }
    dialogues = [
        {"dialogue_id": "H88", "initial_as_of": "2026-10-11", "turns": [
            {"turn_id": "H88.T01", "message": "ACME FY2025 revenue"},
        ]},
        {"dialogue_id": "H89", "initial_as_of": "2026-10-11", "turns": [
            {"turn_id": "H89.T01", "message": "ACME FY2025 revenue"},
        ]},
    ]
    report = run_pair(
        dialogues, factories, budget, Decimal("0.012"), output,
        lambda: {"publication": "fixture"}, {}, fixture=True,
    )
    assert report["stop"] == "budget_stop"
    assert report["status"] == "stopped"
    assert len(dispatches) == 2
    assert report["budget_after"]["batch"]["known_usd"] == "0.010"
    assert report["budget_after"]["batch"]["unresolved_usd"] == "0"
    assert len(report["order"]) == 2
    assert json.loads((output / "window-observations.jsonl").read_text())["outcome"] == "answered"
    assert json.loads((output / "summary-observations.jsonl").read_text())["outcome"] == "budget_exhausted"


def test_reviewed_memory_entry_opens_and_cleans_up_an_isolated_namespace(fixture, tmp_path, monkeypatch):
    _, repo, _, _ = fixture
    draft = tmp_path / "reviewed-test-fixture"
    draft.mkdir()
    manifest = json.loads((DATASET / "manifest.json").read_text())
    for filename in manifest["files"]:
        (draft / filename).write_bytes((DATASET / filename).read_bytes())
    (draft / "manifest.json").write_text(json.dumps({**manifest, "status": "reviewed_acceptance"}))
    sources = [json.loads(line) for line in (draft / "source_catalog.jsonl").read_text().splitlines()]
    documents = {item["document_id"]: item for item in sources}
    snapshot = {
        "documents": documents,
        "indexed_documents": [
            {"document_id": key, "signature": "fixture", "chunks": 1} for key in documents
        ],
    }
    sandbox = tmp_path / "private-runs"
    budget = Budget(tmp_path / "fixture-budget.jsonl")
    monkeypatch.setattr(conversation_memory_run, "PRIVATE_RUNS", sandbox)
    monkeypatch.setattr(conversation_memory_run, "shared_budget", lambda _: budget)
    monkeypatch.setattr(conversation_memory_run, "current_publication", lambda _: snapshot)
    schemas = set()

    def observe_setup(inputs, factories, *_):
        assert len(inputs) == 4 and set(factories) == {"window", "summary"}
        for factory in factories.values():
            with factory("offline-fixture") as service:
                schema = service.repository.schema
                assert schema != repo.schema and schema.startswith("finrag_conversations_t")
                service.repository.create("offline-fixture", date(2026, 3, 1))
                schemas.add(schema)
        return {"setup": "verified_without_starts"}

    monkeypatch.setattr(conversation_memory_run, "run_pair", observe_setup)
    assert conversation_memory_run.run_approved(
        draft, sandbox / "probe", None, Decimal(".01"), Decimal(1), Decimal(2),
    ) == {"setup": "verified_without_starts"}
    assert len(schemas) == 1
    [schema] = schemas
    row = repo.connection.execute("SELECT to_regnamespace(%s) AS namespace", (schema,)).fetchone()
    assert row["namespace"] is None
    assert budget.snapshot()["known_peak_list_cost_usd"] == "0"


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


def test_mock_readiness_requires_its_schema_and_never_opens_billing(fixture, monkeypatch):
    from finrag.serving import readiness

    client, repo, _, _ = fixture
    monkeypatch.setattr(readiness, "check_budget", lambda cfg: pytest.fail("budget probe in mock"))
    monkeypatch.setattr(readiness, "resources", lambda *args, **kwargs: pytest.fail("source probe in mock"))
    assert client.get("/readyz").json() == {"status": "ready", "checks": {"conversation_store": True}}
    assert not repo.list("readiness")
    repo.connection.execute("ALTER TABLE checkpoint_writes RENAME TO missing_for_probe")
    assert client.get("/readyz").status_code == 503
    assert client.get("/livez").status_code == 200


@pytest.mark.parametrize("stop", ["caller", "shutdown"])
def test_cancellation_during_admission_drains_without_dispatch(fixture, monkeypatch, stop):
    import asyncio
    from threading import Event

    from starlette.requests import Request

    from finrag.agent.conversation_mock import MockConversationPolicy

    client, repo, _, factory = fixture
    app = create_app(ServingConfig(), conversation_factory=factory)
    c = create(client)
    entered, resume, finished = Event(), Event(), Event()
    admitted = []
    real_admit = ConversationRepository.admit
    calls = []

    def paused(self, *args):
        result = real_admit(self, *args)
        if result[1]:
            admitted.append(result[0].id)
            entered.set()
            assert resume.wait(5)
            finished.set()
        return result

    monkeypatch.setattr(ConversationRepository, "admit", paused)
    monkeypatch.setattr(MockConversationPolicy, "__call__", lambda *args: calls.append(1))
    cookie = client.cookies.get(COOKIE)
    request = Request({"type": "http", "headers": [(b"cookie", f"{COOKIE}={cookie}".encode())]})
    endpoint = next(r.endpoint for r in app.routes if r.path == "/conversations/{cid}/turns/stream")
    data = payload(c, SCENARIOS[1])

    async def interrupt():
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        task = asyncio.create_task(endpoint(c["id"], TurnInput(**data), request))
        shutdown = None
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            if stop == "caller":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                shutdown = asyncio.create_task(lifespan.__aexit__(None, None, None))
                await asyncio.sleep(0)
                assert not shutdown.done()
            assert app.state.admission.slots._value == 1
        finally:
            resume.set()
            assert await asyncio.to_thread(finished.wait, 5)
            if not task.cancelled():
                await task
            if shutdown:
                await shutdown
            else:
                await lifespan.__aexit__(None, None, None)
        assert app.state.admission.slots._value == 2
        assert not app.state.cancellations

    asyncio.run(interrupt())
    assert calls == []
    saved = repo.get(c["id"], digest(cookie))
    assert saved.active_turn_id is None and saved.revision == 1
    turn = repo.turn(c["id"], digest(cookie), admitted[0])
    assert turn.result.outcome == "cancelled" and not turn.result.billing_unknown
    duplicate, token = repo.admit(c["id"], digest(cookie), TurnInput(**data))
    assert token is None and duplicate == turn


def test_concurrent_sessions_survive_app_restart_without_reexecution(fixture, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    from finrag.agent.conversation_mock import MockConversationPolicy

    client, repo, app, factory = fixture
    started, resume = Barrier(3), Event()
    original = MockConversationPolicy.__call__
    dispatched = []

    def overlap(self, prepared, turn, trace, control):
        dispatched.append(turn.id)
        if turn.sequence == 1:
            started.wait(timeout=5)
            assert resume.wait(5)
        return original(self, prepared, turn, trace, control)

    monkeypatch.setattr(MockConversationPolicy, "__call__", overlap)

    def new_session():
        c = create(client)
        headers = {"cookie": f"{COOKIE}={client.cookies.get(COOKIE)}"}
        client.cookies.clear()
        return c, headers

    def run_session(c, headers):
        path = f"/conversations/{c['id']}/turns/stream"
        receipts = []
        for item in SCENARIOS:
            body = payload(c, item, clarification=c["pending"]["id"] if c["pending"] else None)
            response = client.post(path, headers=headers, json=body)
            assert response.status_code == 200
            data = json.loads(response.text.rsplit("event: result\ndata: ", 1)[1])
            turn = data["turn"]
            assert turn["conversation_id"] == c["id"] and turn["sequence"] == c["revision"] + 1
            result = turn["result"]
            assert not result["error_code"] and result["usage"]["provider_calls"] == 0
            assert set(result["source_turn_ids"]) <= {item[0] for item in receipts}
            c = data["conversation"]
            receipts.append((turn["id"], body, data["trace"]["run_id"]))
        return receipts

    sessions = [new_session(), new_session()]
    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(run_session, *s) for s in sessions]
        try:
            started.wait(timeout=5)
            c, headers = sessions[0]
            busy = client.post(f"/conversations/{c['id']}/turns/stream",
                               headers=headers, json=payload(c, SCENARIOS[0]))
            assert busy.status_code == 429 and len(dispatched) == 2
        finally:
            resume.set()
        results = [job.result(timeout=10) for job in jobs]
    assert not app.state.cancellations and app.state.admission.slots._value == 2
    with TestClient(create_app(ServingConfig(), conversation_factory=factory)) as restarted:
        for index, (c, headers) in enumerate(sessions):
            path = f"/conversations/{c['id']}"
            other = sessions[1 - index][1]
            assert restarted.get(path, headers=other).status_code == 404
            for turn_id, body, run_id in results[index]:
                response = restarted.post(path + "/turns/stream", headers=headers, json=body)
                assert response.status_code == 200
                snapshot = json.loads(response.text.rsplit("event: result\ndata: ", 1)[1])
                assert snapshot["turn"]["id"] == turn_id and snapshot["trace"]["run_id"] == run_id
                assert snapshot["conversation"]["revision"] == len(SCENARIOS)
                assert restarted.get(path + "/turns/" + turn_id, headers=other).status_code == 404
    assert len(set(dispatched)) == len(dispatched) == 2 * len(SCENARIOS)
    assert repo.connection.execute("SELECT count(*) AS n FROM conversation_turns").fetchone()["n"] == len(dispatched)


def test_admission_error_does_not_leak_capacity_or_private_exception(fixture, monkeypatch):
    client, _, app, _ = fixture
    c = create(client)

    def fault(*args):
        raise RuntimeError("private-database-error")

    monkeypatch.setattr(ConversationRepository, "admit", fault)
    for _ in range(3):
        reply = client.post(f"/conversations/{c['id']}/turns/stream", json=payload(c, SCENARIOS[0]))
        assert reply.status_code == 503 and reply.json() == {"detail": "conversation_storage_unavailable"}
        assert not app.state.cancellations and app.state.admission.slots._value == 2


def test_other_worker_can_cancel_only_its_own_running_conversation(fixture, monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from finrag.agent.conversation_mock import MockConversationPolicy

    _, repo, _, factory = fixture
    cfg = ServingConfig(max_inflight=2)
    root = tmp_path / "shared"
    first = create_app(cfg, conversation_factory=factory, admission_root=root)
    second = create_app(cfg, conversation_factory=factory, admission_root=root)
    entered, release, calls = Event(), Event(), []
    original = MockConversationPolicy.__call__
    ledger = Budget(tmp_path / "simulated-ledger.jsonl")

    def blocked(self, *args):
        calls.append(1)
        token = ledger.reserve("0.01", "fixture", "planning")
        entered.set()
        assert release.wait(8)
        # A late provider response must still settle, even after cancellation.
        ledger.settle(token, "0.002", {"fixture": True})
        return original(self, *args)

    monkeypatch.setattr(MockConversationPolicy, "__call__", blocked)
    with TestClient(first) as a, TestClient(second) as b, ThreadPoolExecutor(1) as pool:
        mine = create(a)
        theirs = create(b)
        content = payload(mine, SCENARIOS[1])
        future = pool.submit(send, a, mine, content)
        try:
            assert entered.wait(5)
            who = digest(a.cookies.get(COOKIE))
            tid = repo.get(mine["id"], who).active_turn_id
            cancel_url = f"/conversations/{mine['id']}/turns/{tid}/cancel"
            assert a.post(f"/queries/{tid}/cancel").status_code == 404
            assert b.post(f"/queries/{tid}/cancel").status_code == 404
            assert b.post(cancel_url).status_code == 404
            assert b.post(f"/conversations/{theirs['id']}/turns/{tid}/cancel").status_code == 404
            assert not first.state.cancellations[tid].is_set()
            b.cookies.clear()
            b.cookies.set(COOKIE, a.cookies.get(COOKIE))
            prior, _ = send(b, mine, content)
            assert prior["turn"]["id"] == tid and prior["turn"]["status"] == "running"
            assert calls == [1]
            with second.state.admission.enter():
                another = create(b)
                reply = b.post(f"/conversations/{another['id']}/turns/stream", json=content)
                assert reply.status_code == 429
                assert not repo.history(another["id"], who)
                assert b.post(cancel_url).json()["status"] == "cancellation_requested"
                assert first.state.cancellations[tid].is_set()
                assert b.post(f"/conversations/{another['id']}/turns/stream", json=content).status_code == 429
        finally:
            release.set()
        final, _ = future.result(timeout=6)
        assert final["turn"]["result"]["outcome"] == "cancelled"
        assert b.post(cancel_url).json()["status"] == "not_running"
        cached, _ = send(b, mine, content)
        assert cached["turn"]["id"] == tid and calls == [1]
        settlement = ledger.snapshot()
        assert Decimal(settlement["known_peak_list_cost_usd"]) == Decimal("0.002")
        assert Decimal(settlement["unresolved_reserved_usd"]) == 0
        assert not cached["turn"]["result"]["billing_unknown"]
        fresh, _ = send(b, another, content)
        assert fresh["turn"]["result"]["outcome"] != "cancelled" and calls == [1, 1]
        assert len(repo.history(mine["id"], who)) == 1
        assert first.state.admission.slots._value == second.state.admission.slots._value == 2
