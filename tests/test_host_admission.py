"""Same-host HTTP admission. No providers, live server or persistent ledger."""

import os
from multiprocessing import get_context
from threading import Event

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from finrag.serving.admission import Admission, request_key
from finrag.serving.api import create_app
from finrag.serving.config import ServingConfig


def hold_in_process(root, pipe):
    gate = Admission(1, root)
    lease = gate.acquire(request_key("query", "active"))
    pipe.send("acquired")
    while True:
        command = pipe.recv()
        if command == "crash":
            os._exit(17)
        if command == "stop":
            lease.release()
            break
        pipe.send(lease.is_set())


@pytest.mark.parametrize("exit_mode", ["stop", "crash"])
def test_distinct_process_cancellation_holds_capacity_until_exit(tmp_path, exit_mode):
    ctx = get_context("spawn")
    other, child = ctx.Pipe()
    process = ctx.Process(target=hold_in_process, args=(tmp_path, child))
    process.start()
    try:
        assert other.poll(10) and other.recv() == "acquired"
        gate = Admission(1, tmp_path)
        assert not gate.cancel(request_key("turn", "active"), None)
        other.send("check")
        assert other.poll(5) and not other.recv()
        assert gate.cancel(request_key("query", "active"), None)
        other.send("check")
        assert other.poll(5) and other.recv()
        with pytest.raises(HTTPException) as err, gate.enter():
            pytest.fail("cancelled worker still owns its slot")
        assert err.value.status_code == 429
        other.send(exit_mode)
        process.join(5)
        assert process.exitcode == (17 if exit_mode == "crash" else 0)
        assert not gate.cancel(request_key("query", "active"), None)
        lease = gate.acquire(request_key("query", "next"))
        try:
            assert not gate.cancel(request_key("query", "active"), None)
            assert not lease.is_set()
        finally:
            lease.release()
    finally:
        if process.is_alive():
            process.terminate()
            process.join(5)
        child.close()
        other.close()


def test_bounded_private_records_and_safe_limit_changes(tmp_path):
    root = tmp_path / "slots"
    one = Admission(1, root)
    two = Admission(2, root)
    key = request_key("turn", "private user", "private conversation", "private message")
    first = one.acquire(key)
    try:
        with pytest.raises(HTTPException) as err, two.enter():
            pytest.fail("mixed limits must fail closed")
        assert err.value.status_code == 503
        assert not two.cancel(request_key("query", "private message"), None)
        assert two.cancel(key, None) and first.is_set()
    finally:
        first.release()
    with two.enter(), two.enter():
        with pytest.raises(HTTPException) as err, Admission(2, root).enter():
            pytest.fail("third slot")
        assert err.value.status_code == 429
    assert len(list(root.iterdir())) == 3
    for path in root.iterdir():
        assert path.stat().st_mode & 0o077 == 0
        assert path.stat().st_size <= 33 and b"private" not in path.read_bytes()
    with one.enter():
        pass


def test_bad_registry_is_fail_closed_and_never_starts_work(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("provider dispatch despite missing admission")

    monkeypatch.setattr("finrag.serving.api.query", unexpected)
    root = tmp_path / "broken"
    root.write_text("private")
    app = create_app(ServingConfig(max_inflight=1), admission_root=root)
    with TestClient(app) as client:
        for endpoint in ("/query", "/query/stream"):
            r = client.post(endpoint, json={"question": "example", "as_of": "2025-01-01"})
            assert r.status_code == 503 and r.json() == {"detail": "admission_unavailable"}
    assert app.state.admission.slots._value == 1


def test_http_stream_and_single_query_share_one_host_pool(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    entered, release = Event(), Event()
    ids = []

    def blocked(*args, query_id, cancelled, **kwargs):
        ids.append(query_id)
        entered.set()
        assert release.wait(5) and cancelled()
        return {"query_id": query_id, "status": "cancelled", "stages": []}

    monkeypatch.setattr("finrag.serving.api.query", blocked)
    cfg = ServingConfig(max_inflight=1)
    body = {"question": "example", "as_of": "2025-01-01"}
    with TestClient(create_app(cfg, admission_root=tmp_path)) as a, \
            TestClient(create_app(cfg, admission_root=tmp_path)) as b, ThreadPoolExecutor(1) as pool:
        future = pool.submit(a.post, "/query/stream", json=body)
        try:
            assert entered.wait(5)
            assert b.post("/query", json=body).status_code == 429
            assert b.post(f"/queries/{ids[0]}/cancel").status_code == 200
            assert b.post("/query/stream", json=body).status_code == 429
        finally:
            release.set()
        assert "event: result" in future.result(timeout=5).text
        assert b.post(f"/queries/{ids[0]}/cancel").status_code == 404
        assert len(ids) == 1


def test_registry_contention_is_bounded_and_never_retries_capacity(tmp_path, monkeypatch):
    import asyncio
    import fcntl

    async def scenario():
        gate = Admission(1, tmp_path)
        key = request_key("query", "contended")
        pauses = []

        async def pause(delay):
            pauses.append(delay)

        monkeypatch.setattr(asyncio, "sleep", pause)
        with (tmp_path / "registry").open("wb") as locked:
            fcntl.flock(locked, fcntl.LOCK_EX)
            with pytest.raises(HTTPException) as err:
                await gate.acquire_async(key)
            assert err.value.status_code == 429
            assert 0 < sum(pauses) <= 0.02 and gate.slots._value == 1
        pauses.clear()
        with gate.enter():
            with pytest.raises(HTTPException) as err:
                await gate.acquire_async(key)
            assert err.value.status_code == 429 and not pauses

    asyncio.run(scenario())


def test_cancel_while_waiting_for_registry_owns_no_slot(tmp_path):
    import asyncio
    import fcntl

    async def scenario():
        gate = Admission(1, tmp_path)
        with (tmp_path / "registry").open("wb") as locked:
            fcntl.flock(locked, fcntl.LOCK_EX)
            task = asyncio.create_task(gate.acquire_async(request_key("turn", "stopped")))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert gate.slots._value == 1
        with gate.enter():
            pass

    asyncio.run(scenario())
