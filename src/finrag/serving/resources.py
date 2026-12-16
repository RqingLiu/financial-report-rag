"""One bounded pipeline for real queries and the optional HTTP API; no gold imports."""

import json
import os
from contextlib import ExitStack, contextmanager
from decimal import Decimal, InvalidOperation

from dotenv import dotenv_values

from finrag.agent.planner import PlanRejected
from finrag.core.config import ROOT, settings
from finrag.core.models import IndexConfig
from finrag.providers.llm import Budget, DeepSeek, OpenAIMini, OpenAITerra
from finrag.providers.voyage import CrossEncoder, DocumentEmbedder
from finrag.retrieval.store import LiveStore
from finrag.serving.config import ServingConfig


def load_config(path=None):
    return ServingConfig(**json.loads((path or ROOT / "configs/serving.json").read_text()))


def index_config(config):
    rows = json.loads((ROOT / "configs/indexes.json").read_text())
    return next(IndexConfig(**r) for r in rows if r["name"] == config.pipeline.index_name)


def browser_config(config, *, direct=False):
    """Allow an explicit local server ceiling without granting it to CLI jobs or experiments."""
    values = dotenv_values(ROOT / ".env", interpolate=False)
    limits = {}
    provider = "OPENAI" if direct else "DEEPSEEK"
    for key in ("PROJECT", provider):
        name = f"FINRAG_SERVING_{key}_LIMIT_USD"
        raw = os.environ.get(name, values.get(name))
        if raw is not None:
            limits[key] = raw
    local = config.model_copy()
    if direct:
        local._browser_chat = "terra"
    if not limits:
        if direct:
            local._browser_account = "openai"
            local._browser_limit = Decimal(str(config.stop_usd))
        return local
    if len(limits) != 1:
        raise ValueError("conflicting_browser_limits")
    key, raw = limits.popitem()
    try:
        limit = Decimal(raw)
    except InvalidOperation:
        raise ValueError("invalid_browser_limit") from None
    if not limit.is_finite() or limit <= 0 or not config.run_policy.max_request_usd:
        raise ValueError("invalid_browser_limit")
    local._browser_limit = limit
    local._browser_account = provider.lower() if key == provider else None
    return local


def shared_budget(config):
    path = ROOT / "data/cache/baseline/budget.jsonl"
    if config._browser_limit is not None:
        return Budget(path, stop_usd=config._browser_limit, authorization_usd=config._browser_limit,
                      account=config._browser_account)
    return Budget(path, stop_usd=config.stop_usd)


def safe_failure(exc):
    # Never render exception text from psycopg/httpx/Pydantic (can contain inputs/credentials).
    return {
        "type": type(exc).__name__,
        "code": str(exc)
        if isinstance(exc, PlanRejected)
        else getattr(exc, "code", "operation_failed_see_stage_and_exception_type"),
    }


def _chat_settings(provider):
    clients = {
        "deepseek": (DeepSeek, ("DEEPSEEK_API_KEY",)),
        "terra": (OpenAITerra, ("OPENAI_API_KEY", "OPEN_AI_KEY")),
        "openai": (OpenAIMini, ("OPENAI_API_KEY", "OPEN_AI_KEY")),
    }
    if provider not in clients:
        raise ValueError("unsupported_chat_provider")
    client, names = clients[provider]
    for source in (os.environ, dotenv_values(ROOT / ".env", interpolate=False)):
        for name in names:
            key = (source.get(name) or "").strip()
            if key:
                return client, key
    raise ValueError("generation_key_missing")


def chat_client(provider, budget):
    client, key = _chat_settings(provider)
    return client(key, budget)


def credentials_configured(provider="deepseek"):
    try:
        _chat_settings(provider)
        return bool(settings().voyage_api_key.get_secret_value().strip())
    except ValueError:
        return False


@contextmanager
def resources(config, *, models=True, operation_budget=None, chat_provider=None):
    s = settings()
    with ExitStack() as stack:
        store = LiveStore(s.database_url.get_secret_value(), config, index_config(config))
        stack.callback(store.close)
        if not models:
            yield store, None, None, None
            return
        budget = operation_budget if operation_budget is not None else shared_budget(config)
        llm = chat_client(chat_provider or config._browser_chat, budget)
        stack.callback(llm.close)
        embedder = DocumentEmbedder(
            s.voyage_api_key.get_secret_value(),
            ROOT / "data/cache/embeddings",
            model=store.index_config.embedding_model,
            dimension=store.index_config.dimension,
            shared_budget=budget,
        )
        stack.callback(embedder.close)
        ce = None
        if config.reranker == "crossencoder":
            ce = CrossEncoder(
                s.voyage_api_key.get_secret_value(),
                budget,
                ROOT / "data/cache/crossencoder",
                model=config.crossencoder_model,
            )
            stack.callback(ce.close)
        yield store, llm, embedder, ce
