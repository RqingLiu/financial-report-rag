"""Bounded API adapters; fixed shared ledger counts all new baseline API requests."""

import fcntl
import json
import math
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx

from finrag.providers.embedding import VoyageEmbedder

D = Decimal
_SCOPE = ContextVar("finrag_budget_scope", default=None)


@contextmanager
def budget_scope(scope_id, limit_usd):
    """Additional experiment cap in the same ledger, including prior resumed holds."""
    limit = D(str(limit_usd))
    if not limit.is_finite() or limit <= 0:
        raise ValueError("invalid_batch_budget")
    token = _SCOPE.set((scope_id, limit))
    try:
        yield
    finally:
        _SCOPE.reset(token)


PRICE_SOURCES = {
    "checked_at": "2026-10-26",
    "deepseek": "https://api-docs.deepseek.com/quick_start/pricing/",
    "voyage": "https://docs.voyageai.com/docs/pricing",
    "openai": "https://developers.openai.com/api/docs/pricing/",
    "basis": "conservative peak list cost, no cache discounts/free credits; not an invoice",
}


class BudgetExceeded(RuntimeError):
    def __init__(self, message, *, code="budget_exhausted", available=None, request=None, headroom=None):
        super().__init__(message)
        self.code = code
        self.reservation = {
            "level": code,
            **({"available_usd": str(available), "request_usd": str(request),
                "answer_headroom_usd": str(headroom)} if available is not None else {}),
        }


def deepseek_ceiling_usd(input_bytes, max_tokens):
    # Serialized bytes plus a framing allowance. Charge each call at its own ceiling.
    return (D(input_bytes + 8192) * D("0.30") + D(max_tokens) * D("1.20")) / D(1_000_000)


COMPACT_ANSWER_ALLOWANCE = deepseek_ceiling_usd(48_000, 1024)


class ProviderFailure(RuntimeError):
    """Safe error metadata only; no provider body or credentials."""

    def __init__(self, code, status_code=None):
        self.code, self.status_code = code, status_code
        super().__init__(code)


class Budget:
    def __init__(self, path: Path, stop_usd="5.00", *, authorization_usd="5.00", account=None):
        if account not in (None, "openai", "deepseek"):
            raise ValueError("unsupported_budget_account")
        self.account = account
        self.path = path
        self.stop = D(str(stop_usd))
        self.authorization = D(str(authorization_usd))
        if (
            not self.stop.is_finite() or not self.authorization.is_finite()
            or not D("0") < self.stop <= self.authorization
        ):
            raise ValueError("Stop threshold must be positive and within the authorized amount")
        path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _locked(self, *, read_only=False):
        with self.path.open("r" if read_only else "a+") as stream:
            if not read_only:
                os.chmod(self.path, 0o600)
                fcntl.flock(stream, fcntl.LOCK_EX)
            else:
                # A short settle or fsync should not flap readiness. Never wait on a stuck writer.
                deadline = time.monotonic() + 0.2
                while True:
                    try:
                        fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise
                        time.sleep(min(remaining, 0.01))
            stream.seek(0)
            rows = [json.loads(line) for line in stream if line.strip()]
            try:
                yield rows, stream
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    @staticmethod
    def _state(rows):
        held, spent = {}, D(0)
        for row in rows:
            if row["event"] == "reserve":
                held[row["id"]] = D(row["amount_usd"])
            elif row["event"] == "settle":
                held.pop(row["id"], None)
                spent += D(row["amount_usd"])
        return held, spent

    def _account_state(self, rows):
        if self.account is None:
            return self._state(rows)
        # Settlements only carry an ID. Legacy unlabelled embedding and policy
        # reservations predate separate budgets and count against DeepSeek.
        ids = set()
        for row in rows:
            if row["event"] != "reserve":
                continue
            provider = row["provider"]
            account = row.get("account", "openai" if provider == "openai" else "deepseek")
            if account not in ("deepseek", "openai") or provider not in (account, "voyage", "policy"):
                raise ProviderFailure("invalid_ledger_account")
            if account == self.account:
                ids.add(row["id"])
        return self._state(row for row in rows if row.get("id") in ids)

    @staticmethod
    def _append(stream, row):
        stream.seek(0, 2)
        stream.write(json.dumps({**row, "at": datetime.now(UTC).isoformat()}) + "\n")
        stream.flush()
        os.fsync(stream.fileno())

    def reserve(self, amount, provider, purpose):
        if self.account and provider not in (self.account, "voyage"):
            raise ProviderFailure("provider_budget_mismatch")
        amount = D(str(amount))
        if not amount.is_finite() or amount <= 0:
            raise ValueError("Invalid cost reservation")
        from finrag.agent.policy import current_control

        control = current_control()
        headroom = D(0)
        release = None
        if control:
            control.check()
            if control.phase == "answer":
                release = control.headroom_id
            elif control.answer_expected and not control.answer_started and not control.headroom_id:
                headroom = control.policy.answer_headroom_usd
        with self._locked() as (rows, stream):
            held, spent = self._account_state(rows)
            replaced = held.get(release, D(0))
            if control:
                control.check_reservation(amount + headroom, replace=replaced)
            if any(r["event"] == "halt" for r in rows):
                raise ProviderFailure("ledger_halted_reconcile_before_new_calls")
            project_room = self.stop - spent - sum(held.values(), D(0)) + replaced
            available = project_room
            scope = _SCOPE.get()
            compact_hold = False
            if scope:
                scope_id, limit = scope
                if any(
                    r.get("scope_id") == scope_id
                    and D(r.get("scope_limit_usd", str(limit))) != limit
                    for r in rows
                    if r["event"] == "reserve"
                ):
                    raise ValueError("batch_budget_changed_use_new_scope")
                ids = {
                    r["id"]
                    for r in rows
                    if r["event"] == "reserve" and r.get("scope_id") == scope_id
                }
                scoped_held, scoped_spent = self._state([r for r in rows if r.get("id") in ids])
                batch_room = limit - scoped_spent - sum(scoped_held.values(), D(0))
                if release in scoped_held:
                    batch_room += scoped_held[release]
                # Choose the hold once, against the tighter ceiling. The paid
                # call's full worst-case cost is always reserved unchanged.
                available = min(project_room, batch_room)
                if amount + headroom >= available:
                    compact = min(headroom, COMPACT_ANSWER_ALLOWANCE)
                    if (
                        provider == "deepseek" and purpose == "supervisor_planning"
                        and compact < headroom and amount + compact < available
                    ):
                        headroom, compact_hold = compact, True
            if amount + headroom >= available:
                if available == project_room:
                    raise BudgetExceeded("Shared baseline budget reached; no request submitted",
                                         code="project_budget_exhausted", available=available,
                                         request=amount, headroom=headroom)
                raise BudgetExceeded("batch_budget_exhausted", code="batch_budget_exhausted",
                                     available=available, request=amount, headroom=headroom)
            metadata = {"scope_id": scope[0], "scope_limit_usd": str(scope[1])} if scope else {}
            if self.account:
                metadata["account"] = self.account
            if control:
                metadata.update(run_id=control.run_id, operation_id=control.operation_id)
            if release:
                self._append(
                    stream,
                    {
                        "event": "settle",
                        "id": release,
                        "amount_usd": "0",
                        "usage": {"policy_hold": "answer_started"},
                    },
                )
                control.settled(release, D(0))
                control.headroom_id = None
                control.headroom_ledger = None
            if control and control.phase == "answer":
                control.answer_started = True
            if headroom:
                rid = uuid4().hex
                self._append(
                    stream,
                    {
                        "event": "reserve",
                        "id": rid,
                        "amount_usd": str(headroom),
                        "provider": "policy",
                        "purpose": "answer_headroom",
                        **({"headroom_mode": "compact_batch_allowance"} if compact_hold else {}),
                        **metadata,
                    },
                )
                control.reserved(rid, headroom)
                control.headroom_id, control.headroom_ledger = rid, self
            request_id = uuid4().hex
            self._append(
                stream,
                {
                    "event": "reserve",
                    "id": request_id,
                    "amount_usd": str(amount),
                    "provider": provider,
                    "purpose": purpose,
                    **metadata,
                },
            )
            if control:
                control.reserved(request_id, amount)
        return request_id

    def release_policy_hold(self, request_id):
        with self._locked() as (rows, stream):
            held, _ = self._state(rows)
            record = next(
                (r for r in rows if r["event"] == "reserve" and r["id"] == request_id), None
            )
            if not record or record.get("provider") != "policy":
                raise ValueError("not_a_policy_hold")
            if request_id in held:
                self._append(
                    stream,
                    {
                        "event": "settle",
                        "id": request_id,
                        "amount_usd": "0",
                        "usage": {"policy_hold": "unused_released"},
                    },
                )
        from finrag.agent.policy import current_control

        if control := current_control():
            control.settled(request_id, D(0))

    def settle(self, request_id, amount, usage):
        amount = D(str(amount))
        if not amount.is_finite() or amount < 0:
            raise ValueError("Invalid settlement")
        with self._locked() as (rows, stream):
            held, _ = self._state(rows)
            if request_id not in held:
                raise ValueError("Unknown/already settled reservation")
            reserved = held[request_id]
            self._append(
                stream,
                {"event": "settle", "id": request_id, "amount_usd": str(amount), "usage": usage},
            )
            from finrag.agent.policy import current_control

            if control := current_control():
                control.settled(request_id, amount)
            if amount > reserved:
                # Preserve the observed cost, then fail closed on incorrect ceiling assumptions.
                self._append(
                    stream,
                    {"event": "halt", "id": request_id, "reason": "usage_exceeded_reservation"},
                )
                raise ProviderFailure("usage_exceeded_reservation")

    def check_halt(self):
        with self._locked() as (rows, _):
            if any(r["event"] == "halt" for r in rows):
                raise ProviderFailure("ledger_halted_reconcile_before_new_calls")

    def snapshot(self, *, read_only=False):
        with self._locked(read_only=read_only) as (rows, _):
            held, spent = self._account_state(rows)
        scoped = {}
        if scope := _SCOPE.get():
            ids = {
                r["id"] for r in rows if r["event"] == "reserve" and r.get("scope_id") == scope[0]
            }
            scope_held, scope_spent = self._state([r for r in rows if r.get("id") in ids])
            scoped = {
                "batch": {
                    "scope_id": scope[0],
                    "limit_usd": str(scope[1]),
                    "known_usd": str(scope_spent),
                    "unresolved_usd": str(sum(scope_held.values(), D(0))),
                }
            }
        return {
            **scoped,
            **({"account": self.account} if self.account else {}),
            "known_peak_list_cost_usd": str(spent),
            "unresolved_reserved_usd": str(sum(held.values(), D(0))),
            "unresolved_requests": list(held),
            "stop_usd": str(self.stop),
            "authorization_usd": str(self.authorization),
            "basis": PRICE_SOURCES,
            "halted": any(r["event"] == "halt" for r in rows),
        }


def integer_usage(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ProviderFailure("invalid_usage")
    return value


class PaidClient:
    def __init__(self, client, budget):
        self.client, self.budget = client, budget

    def post(self, endpoint, payload, ceiling, provider, purpose):
        from finrag.agent.policy import current_control

        control = current_control()
        while True:
            if control:
                control.check_provider()
            self.budget.check_halt()
            reservation = self.budget.reserve(ceiling, provider, purpose)
            from finrag.agent.policy import PolicyStop

            try:
                kwargs = {}
                if control:
                    # Phase timeouts bound blocking; they do not preempt synchronous I/O.
                    kwargs["timeout"] = httpx.Timeout(
                        **{
                            phase: control.timeout(seconds)
                            for phase, seconds in self.client.timeout.as_dict().items()
                        }
                    )
                    control.provider_started(provider, purpose)
            except PolicyStop:
                self.budget.settle(reservation, "0", {"not_submitted": "policy_stop"})
                raise
            try:
                response = self.client.post(endpoint, json=payload, **kwargs)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                self.budget.settle(reservation, "0", {"not_submitted": type(exc).__name__})
                if control and control.connect_recovery():
                    continue
                raise ProviderFailure("connection_not_established") from None
            except httpx.TransportError:
                raise ProviderFailure("transport_failure_billing_unknown") from None
            break
        if response.status_code != 200:
            # Conservative: leave reservation held pending reconciliation.
            raise ProviderFailure("provider_http_error", response.status_code)
        try:
            data = response.json()
        except ValueError:
            raise ProviderFailure("invalid_response_billing_unknown") from None
        return data, reservation


class _ChatClient:
    """Shared accounting and response contract for fixed chat endpoints."""

    def __init__(self, api_key, budget, transport=None):
        self.http = httpx.Client(
            base_url=self.base_url,
            timeout=60,
            transport=transport,
            headers={"Authorization": f"Bearer {api_key}"},
        )
        self.paid = PaidClient(self.http, budget)
        self.budget = budget

    def close(self):
        self.http.close()

    def _complete(self, messages, output_limit, json_object, purpose, **options):
        if not 1 <= output_limit <= 4096:
            raise ValueError("Baseline max_tokens must be 1..4096")
        payload = {"model": self.model, "messages": messages, "stream": False, **options}
        if json_object:
            payload["response_format"] = {"type": "json_object"}
        prompt_bytes = len(json.dumps(messages, ensure_ascii=False).encode())
        if "response_format" in options:
            prompt_bytes += len(json.dumps(options["response_format"]).encode())
        ceiling = self.price(prompt_bytes + 8192, output_limit)
        data, reservation = self.paid.post("/chat/completions", payload, ceiling, self.provider, purpose)
        try:
            usage = data["usage"]
            prompt = integer_usage(usage["prompt_tokens"])
            completion = integer_usage(usage["completion_tokens"])
            if integer_usage(usage["total_tokens"]) != prompt + completion:
                raise ProviderFailure("invalid_usage_sum")
        except (KeyError, TypeError):
            raise ProviderFailure("missing_usage_billing_unknown") from None
        cost = self.price(prompt, completion)
        self.budget.settle(reservation, cost, usage)
        try:
            choice = data["choices"][0]
            answer = choice["message"]["content"]
            if not isinstance(answer, str) or not answer.strip():
                raise ProviderFailure("empty_answer")
        except (KeyError, IndexError, TypeError):
            raise ProviderFailure("invalid_completion") from None
        return {
            "answer": answer,
            "provider_response_id": data.get("id"),
            "response_model": data.get("model"),
            "requested_model": payload["model"],
            "documented_version": self.documented_version,
            "usage": usage,
            "peak_list_cost_usd": str(cost),
            "finish_reason": choice.get("finish_reason"),
            "parameters": {k: v for k, v in payload.items() if k != "messages"},
            "reservation_id": reservation,
        }

    def price(self, prompt, completion):
        return (D(prompt) * self.input_rate + D(completion) * self.output_rate) / D(1_000_000)


class DeepSeek(_ChatClient):
    provider = "deepseek"
    base_url = "https://api.deepseek.com"
    model = "deepseek-flash"
    documented_version = "DeepSeek-V4.1-Flash-1017 (docs, not response verification)"
    input_rate, output_rate = D("0.30"), D("1.20")

    def generate(self, messages, max_tokens=4096, *, json_object=False, purpose="baseline_answer"):
        return self._complete(messages, max_tokens, json_object, purpose, max_tokens=max_tokens,
                              temperature=0, thinking={"type": "disabled"})


class OpenAIMini(_ChatClient):
    """Opt-in benchmark arm. No endpoint overrides or shared provider credentials."""
    provider = "openai"
    base_url = "https://api.openai.com/v1/"
    model = "gpt-5.4-mini-2026-03-17"
    documented_version = model
    input_rate, output_rate = D("0.75"), D("4.50")

    def generate_structured(self, messages, response_format, max_tokens=420, *, purpose="supervisor_planning"):
        """Opt-in planning experiment. Include the schema in the shared budget reservation."""
        if response_format.get("type") != "json_schema" or response_format.get("json_schema", {}).get("strict") is not True:
            raise ValueError("strict_schema_required")
        return self._complete(messages, max_tokens, False, purpose, max_completion_tokens=max_tokens,
                              reasoning_effort="none", store=False, response_format=response_format)

    def generate(self, messages, max_tokens=4096, *, json_object=False, purpose="baseline_answer"):
        return self._complete(messages, max_tokens, json_object, purpose, max_completion_tokens=max_tokens,
                              reasoning_effort="none", store=False)


class OpenAITerra(OpenAIMini):
    """Structured chat adapter used by the direct Supervisor regression."""

    model = documented_version = "gpt-5.6-terra"
    input_rate, output_rate = D("2"), D("12")


class BudgetedVoyage(VoyageEmbedder):
    """Reuse existing cache keys/vectors; use shared reservations instead of legacy retries."""

    def __init__(self, *args, shared_budget, **kwargs):
        super().__init__(*args, **kwargs)
        self.shared_budget = shared_budget
        self.paid = PaidClient(self.client, shared_budget)
        self.events = []

    def _request(self, texts, input_type):
        if self.model != "voyage-4-lite" or input_type != "query":
            raise ValueError("Baseline only permits voyage-4-lite query embeddings")
        upper = sum(len(t.encode()) for t in texts) + 1024
        ceiling = D(upper) * D("0.02") / D(1000000)
        data, reservation = self.paid.post(
            "/embeddings",
            {
                "input": texts,
                "model": self.model,
                "input_type": input_type,
                "output_dimension": self.dimension,
                "truncation": False,
            },
            ceiling,
            "voyage",
            "baseline_query_embedding",
        )
        try:
            tokens = integer_usage(data["usage"]["total_tokens"])
        except (KeyError, TypeError):
            raise ProviderFailure("embedding_missing_usage_billing_unknown") from None
        cost = D(tokens) * D("0.02") / D(1000000)
        self.shared_budget.settle(reservation, cost, {"total_tokens": tokens})
        vectors = [r["embedding"] for r in sorted(data["data"], key=lambda r: r["index"])]
        if len(vectors) != len(texts) or any(len(v) != self.dimension for v in vectors):
            raise ProviderFailure("embedding_dimension_mismatch")
        if any(not math.isfinite(x) for v in vectors for x in v):
            raise ProviderFailure("embedding_nonfinite")
        record = {
            "model": self.model,
            "input_type": input_type,
            "tokens": tokens,
            "peak_list_cost_usd": str(cost),
            "reservation_id": reservation,
        }
        self.events.append(record)
        return vectors
