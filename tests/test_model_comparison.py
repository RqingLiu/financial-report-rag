"""Accounting and isolation tests for the optional model benchmark."""

import json
from decimal import Decimal

import httpx
import pytest

from finrag.providers.llm import Budget, BudgetExceeded, DeepSeek, OpenAIMini, budget_scope
from finrag.serving import resources


@pytest.mark.parametrize(
    "model,endpoint,fee",
    [
        (OpenAIMini, "https://api.openai.com/v1/chat/completions", "0.000165"),
        (DeepSeek, "https://api.deepseek.com/chat/completions", "0.000054"),
    ],
)
def test_benchmark_accounting_is_provider_specific(tmp_path, model, endpoint, fee):
    budget = Budget(tmp_path / "usage.jsonl")
    requests = []

    def reply(request):
        requests.append(request)
        assert str(request.url) == endpoint
        body = json.loads(request.content)
        assert body["response_format"] == {"type": "json_object"}
        if model is OpenAIMini:
            assert body["store"] is False and body["reasoning_effort"] == "none"
            assert body["max_completion_tokens"] == 256
            assert "thinking" not in body and "max_tokens" not in body
        else:
            assert body["thinking"] == {"type": "disabled"} and body["max_tokens"] == 256
        return httpx.Response(
            200,
            json={
                "usage": {"total_tokens": 120, "prompt_tokens": 100, "completion_tokens": 20},
                "model": body["model"],
                "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
            },
        )

    llm = model("simulated-credential", budget, transport=httpx.MockTransport(reply))
    messages = [{"role": "user", "content": "Produce JSON."}]
    try:
        with budget_scope("denied", "0.00001"), pytest.raises(BudgetExceeded):
            llm.generate(messages, 256, json_object=True)
        assert not requests
        with budget_scope("pilot", "0.13"):
            result = llm.generate(messages, 256, json_object=True)
            assert len(requests) == 1 and Decimal(result["peak_list_cost_usd"]) == Decimal(fee)
            assert Decimal(budget.snapshot()["batch"]["known_usd"]) == Decimal(fee)
            assert Decimal(budget.snapshot()["batch"]["unresolved_usd"]) == 0
        assert "simulated-credential" not in str(result) + budget.path.read_text()
    finally:
        llm.close()


def test_comparison_never_crosses_credentials(monkeypatch, tmp_path):
    monkeypatch.setattr(resources, "ROOT", tmp_path)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPEN_AI_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "mock-deepseek")
    with pytest.raises(ValueError, match="generation_key_missing"):
        resources.chat_client("openai", None)
    with pytest.raises(ValueError, match="unsupported_chat_provider"):
        resources.chat_client("other", None)
    (tmp_path / ".env").write_text("OPENAI_API_KEY=mock-local\n")
    client = resources.chat_client("openai", None)
    try:
        assert client.http.headers["Authorization"] == "Bearer mock-local"
    finally:
        client.close()


@pytest.mark.parametrize(
    "standard,alias,expected",
    [
        ("", "", "mock-local-alias"),
        ("", "mock-shell-alias", "mock-shell-alias"),
        ("mock-standard", "mock-shell-alias", "mock-standard"),
    ],
)
def test_openai_key_alias(monkeypatch, tmp_path, standard, alias, expected):
    monkeypatch.setattr(resources, "ROOT", tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", standard)
    monkeypatch.setenv("OPEN_AI_KEY", alias)
    (tmp_path / ".env").write_text("OPEN_AI_KEY=mock-local-alias\n")
    client = resources.chat_client("openai", None)
    try:
        assert isinstance(client, OpenAIMini)
        assert client.http.headers["Authorization"] == f"Bearer {expected}"
    finally:
        client.close()
