"""Local conversation endpoints with explicit offline and live execution modes."""

import asyncio
import copy
import json
import re
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import Field

from finrag.agent.conversation import (
    ConversationCoordinator,
    ExistingTurnExecutor,
    prepare_research_turn,
)
from finrag.agent.conversation_baselines import BaselineSelection
from finrag.agent.conversation_history import HistoryRecovery
from finrag.agent.conversation_mock import SCENARIOS, MockConversationPolicy
from finrag.agent.planner import Contract
from finrag.agent.state import TurnInput
from finrag.core.files import atomic_json, digest
from finrag.serving.admission import request_key
from finrag.serving.conversations import ConversationConflict, ConversationRepository
from finrag.serving.resources import resources

COOKIE = "finrag_local_conversation"
LIVE_SCHEMA = "finrag_conversations_live"


class ConversationCreate(Contract):
    as_of: date = Field(default_factory=date.today)


class PrivateTraces:
    def __init__(self, root):
        self.root = Path(root)

    def save(self, turn_id, trace):
        atomic_json(self.path(turn_id), trace)

    def path(self, turn_id):
        if not re.fullmatch(r"[a-f0-9]{32}", turn_id):
            raise HTTPException(404, "turn_not_found")
        return self.root / f"{turn_id}.json"

    def load(self, turn_id):
        path = self.path(turn_id)
        if not path.exists():
            return {"status": "not_recorded", "stages": []}
        return json.loads(path.read_text())


class OfflineConversationService:
    def __init__(self, repository, owner_id, traces):
        self.repository, self.owner_id, self.traces = repository, owner_id, traces
        policy = MockConversationPolicy(repository, owner_id)
        self.coordinator = ConversationCoordinator(
            repository, policy.prepare, policy, enabled=True, trace_sink=traces.save
        )


def offline_factory(dsn, root, schema="finrag_conversations"):
    traces = PrivateTraces(root)

    @contextmanager
    def factory(owner_id):
        repository = ConversationRepository(dsn, schema)
        try:
            yield OfflineConversationService(repository, owner_id, traces)
        finally:
            repository.close()

    return factory


def live_factory(
    dsn, root, config, schema=LIVE_SCHEMA, *, memory_policy=None, operation_budget=None,
    financial_workflow=None, strict_opening=False, short_policy=None, synthesis="legacy",
):
    if synthesis not in {"direct", "legacy", "evidence"} or (synthesis in {"direct", "evidence"} and (
            financial_workflow != "supervisor" or short_policy != "bounded" or memory_policy != "window")):
        raise ValueError("invalid_live_synthesis")
    if config.engine != "langgraph":
        raise ValueError("live_conversations_require_langgraph")
    if memory_policy not in {None, "window", "summary"}:
        raise ValueError("unknown_conversation_memory_policy")
    if short_policy is not None and (strict_opening or financial_workflow != "supervisor"
                                     or short_policy not in {"single", "bounded"}):
        raise ValueError("invalid_short_dialogue_experiment")
    if strict_opening and financial_workflow != "supervisor":
        raise ValueError("strict_opening_requires_supervisor")
    if financial_workflow not in {None, "tools", "supervisor"}:
        raise ValueError("unknown_financial_workflow")
    traces = PrivateTraces(root)

    @contextmanager
    def factory(owner_id):
        repo = ConversationRepository(dsn, schema)

        def prepare(conversation, turn):
            history = repo.recent_history(conversation.id, owner_id, before=turn.sequence)
            return prepare_research_turn(
                conversation, turn, history, presentation_reuse=config.presentation_reuse,
                layered_baselines=bool(memory_policy),
            )

        def execute(prepared, turn, trace, control):
            recovery = None

            def read_older(boundary, limit):
                control.before_sql()
                with repo.connection.transaction():
                    repo.connection.execute("SELECT set_config('statement_timeout', %s, true)", (
                        str(control.sql_timeout_ms(config.sql_timeout_ms)),
                    ))
                    return repo.recent_history(turn.conversation_id, owner_id, before=boundary, limit=limit)

            if short_policy and turn.input.interaction == "message":
                origins = {prepared.peer_turn_id}
                if prepared.saved_comparison:
                    origins.add(prepared.saved_comparison.confirmed_in_turn_id)
                missing = origins - {None, *(row.id for row in prepared.recent_turns)}
                if missing:
                    archived = []
                    with trace.stage("load_history_refs", {"requested": sorted(missing)}) as stage:
                        for origin in sorted(missing):
                            control.before_sql()
                            with repo.connection.transaction():
                                repo.connection.execute("SELECT set_config('statement_timeout', %s, true)", (
                                    str(control.sql_timeout_ms(config.sql_timeout_ms)),
                                ))
                                try:
                                    archived.append(repo.turn(turn.conversation_id, owner_id, origin))
                                except ConversationConflict as exc:
                                    if str(exc) != "turn_not_found":
                                        raise
                        stage["outputs"] = {"loaded": [row.id for row in archived]}
                    prepared = replace(prepared, archived_refs=tuple(archived))
            if memory_policy:
                recovery = HistoryRecovery(memory_policy, turn, prepared.recent_turns, read_older)
            with ExitStack() as stack:
                with trace.stage("resource_setup", {"mode": "live_conversation"}) as stage:
                    control.check()
                    kwargs = {"operation_budget": operation_budget} if operation_budget is not None else {}
                    loaded = stack.enter_context(resources(config, **kwargs))
                    stage["outputs"] = {"engine": config.engine, "reranker": config.reranker}
                control.check()
                baselines = (
                    BaselineSelection(prepared.baseline_registry, prepared.recent_turns)
                    if prepared.baseline_registry is not None else None
                )
                executor = ExistingTurnExecutor(
                    config, *loaded, history_recovery=recovery, baseline_selection=baselines,
                )
                if financial_workflow:
                    from finrag.financial.store import read_facts
                    from finrag.financial.workflow import FinancialTurnExecutor

                    def parallel_read(task, cutoff, report_ids):
                        with resources(config, models=False) as (data_store, *_):
                            return read_facts(data_store, task, cutoff, report_ids)

                    executor = FinancialTurnExecutor(
                        executor, supervised=financial_workflow == "supervisor", read_older=read_older,
                        strict_opening=strict_opening, short_policy=short_policy, synthesis=synthesis,
                        parallel_reader=parallel_read if financial_workflow == "supervisor" else None,
                    )
                return executor(prepared, turn, trace, control)

        try:
            yield SimpleNamespace(
                repository=repo,
                owner_id=owner_id,
                financial_workflow=financial_workflow,
                traces=traces,
                coordinator=ConversationCoordinator(
                    repo,
                    prepare,
                    execute,
                    enabled=True,
                    live=True,
                    policy=config.run_policy,
                    sql_limit=config.pipeline.max_search_calls,
                    trace_sink=traces.save,
                ),
            )
        finally:
            repo.close()

    factory.workflow = {
        "architecture": financial_workflow or "research", "synthesis": synthesis,
        "memory": memory_policy, "planning": short_policy, "chat": config._browser_chat,
    }
    return factory


def owner(request, *, create=False):
    token = request.cookies.get(COOKIE, "")
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        if not create:
            raise HTTPException(404, "conversation_not_found")
        token = uuid4().hex
    return digest(token), token


def translate(exc):
    if isinstance(exc, ConversationConflict):
        code = str(exc)
        raise HTTPException(404 if code.endswith("not_found") else 409, code) from None
    raise HTTPException(503, "conversation_storage_unavailable") from None


def conversation_json(c):
    return c.model_dump(mode="json", exclude={"owner_id"})


def register_conversations(app, gate, factory, finished, *, live=False):
    @app.get("/conversations/config")
    def configuration():
        return {
            "mode": "live_conversation" if live else "offline_mock",
            "paid_calls_enabled": live,
            "workflow": getattr(factory, "workflow", None) if live else None,
            "scenarios": [] if live else SCENARIOS,
        }

    @app.post("/conversations")
    def create(body: ConversationCreate, request: Request, response: Response):
        who, token = owner(request, create=True)
        try:
            with factory(who) as service:
                c = service.repository.create(who, body.as_of)
        except Exception as exc:  # noqa: BLE001 — no database exception text.
            translate(exc)
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict", max_age=2592000)
        return conversation_json(c)

    @app.get("/conversations")
    def listing(request: Request, limit: int = Query(default=30, ge=1, le=100)):
        who, _ = owner(request)
        try:
            with factory(who) as service:
                return {
                    "conversations": [
                        conversation_json(c) for c in service.repository.list(who, limit=limit)
                    ]
                }
        except Exception as exc:  # noqa: BLE001
            translate(exc)

    @app.get("/conversations/{cid}")
    def conversation(
        cid: str,
        request: Request,
        after: int = Query(default=0, ge=0),
        limit: int = Query(default=50, ge=1, le=100),
    ):
        who, _ = owner(request)
        try:
            with factory(who) as service:
                return {
                    "conversation": conversation_json(service.repository.get(cid, who)),
                    "turns": [
                        t.model_dump(mode="json")
                        for t in service.repository.history(cid, who, after=after, limit=limit)
                    ],
                }
        except Exception as exc:  # noqa: BLE001
            translate(exc)

    def turn_snapshot(service, cid, tid):
        t = service.repository.turn(cid, service.owner_id, tid)
        return {
            "turn": t.model_dump(mode="json"),
            "trace": service.traces.load(t.id),
            "conversation": conversation_json(service.repository.get(cid, service.owner_id)),
        }

    @app.get("/conversations/{cid}/turns/{tid}")
    def turn(cid: str, tid: str, request: Request):
        who, _ = owner(request)
        try:
            with factory(who) as service:
                return turn_snapshot(service, cid, tid)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            translate(exc)

    def owned_turn(cid, who, tid):
        try:
            with factory(who) as service:
                return service.repository.turn(cid, who, tid)
        except Exception as exc:  # noqa: BLE001
            translate(exc)

    @app.post("/conversations/{cid}/turns/{tid}/cancel")
    async def cancel(cid: str, tid: str, request: Request):
        who, _ = owner(request)
        record = await run_in_threadpool(owned_turn, cid, who, tid)
        active = record.status == "running" and await gate.cancel_async(
            request_key("turn", who, cid, record.input.client_key), app.state.cancellations.get(tid)
        )
        return {"turn_id": tid, "status": "cancellation_requested" if active else "not_running"}

    @app.post("/conversations/{cid}/turns/stream")
    async def stream(cid: str, message: TurnInput, request: Request):
        who, _ = owner(request)
        cancel_signal = await gate.acquire_async(request_key("turn", who, cid, message.client_key))

        loop = asyncio.get_running_loop()
        queue = asyncio.Queue(maxsize=256)
        disconnected = False
        admission = loop.create_future()
        owned_id = None

        def accepted(turn, duplicate):
            nonlocal owned_id
            if not duplicate:
                owned_id = turn.id
                app.state.cancellations[turn.id] = cancel_signal
            if not admission.cancelled():
                admission.set_result((turn, duplicate))

        def enqueue(kind, payload):
            if disconnected:
                return
            if queue.full():
                queue.get_nowait()
            queue.put_nowait((kind, payload))

        def execute():
            # The worker owns the slot and repository even if the HTTP waiter
            # disappears while the database is committing the admission.
            with factory(who) as service:
                admitted = service.repository.admit(cid, who, message)
                turn, token = admitted
                loop.call_soon_threadsafe(accepted, turn, token is None)

                def on_event(kind, row):
                    payload = copy.deepcopy(row)
                    payload.update(conversation_id=cid, turn_id=turn.id)
                    loop.call_soon_threadsafe(enqueue, kind, payload)

                if token:
                    service.coordinator.submit(
                        cid,
                        who,
                        message,
                        admitted=admitted,
                        cancelled=lambda: cancel_signal.is_set() or app.state.stopping.is_set(),
                        on_event=on_event,
                    )
                return turn_snapshot(service, cid, turn.id)

        async def worker():
            try:
                data = await run_in_threadpool(execute)
                enqueue("result", data)
            except Exception as exc:  # noqa: BLE001 — never send database exception text.
                if not admission.done():
                    admission.set_exception(exc)
                elif not admission.cancelled():
                    enqueue(
                        "failure",
                        {
                            "conversation_id": cid,
                            "turn_id": admission.result()[0].id,
                            "error": "conversation_execution_unavailable",
                        },
                    )
            finally:
                if owned_id:
                    app.state.cancellations.pop(owned_id, None)
                cancel_signal.release()

        task = asyncio.create_task(worker())
        app.state.workers.add(task)
        task.add_done_callback(finished)
        try:
            # Wait for the transaction before issuing HTTP 200. A conflict is 409.
            receipt, duplicate = await admission
        except asyncio.CancelledError:
            disconnected = True
            cancel_signal.set()
            raise
        except Exception as exc:  # noqa: BLE001
            translate(exc)

        async def events():
            nonlocal disconnected
            try:
                yield (
                    "event: accepted\ndata: "
                    + json.dumps(
                        {
                            "conversation_id": cid,
                            "turn_id": receipt.id,
                            "duplicate": duplicate,
                            "status": receipt.status,
                        }
                    )
                    + "\n\n"
                )
                while True:
                    try:
                        kind, payload = await asyncio.wait_for(queue.get(), timeout=15)
                    except TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    yield f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    if kind in {"result", "failure"}:
                        break
            finally:
                disconnected = True
                if not duplicate:
                    cancel_signal.set()

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"},
        )
