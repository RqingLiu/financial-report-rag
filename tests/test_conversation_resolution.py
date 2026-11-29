"""Routing guards use catalog data, not examples from the financial evaluation set."""

from types import SimpleNamespace

from finrag.agent.conversation_resolution import issuer_omission
from finrag.agent.planner import Catalog, ConfirmedContext


def catalog():
    companies = [
        {"ticker": "A1", "name": "Northwind Labs", "aliases": ["北风实验室"]},
        {"ticker": "B2", "name": "Redwood Labs", "aliases": ["红杉实验室"]},
    ]
    filings = [
        SimpleNamespace(
            id=row["ticker"],
            ticker=row["ticker"],
            fiscal_year=2025,
            cik=i,
            period_end="2025-12-31",
            filed_at="2026-01-02",
            form="10-K",
            amends_document_id=None,
        )
        for i, row in enumerate(companies, 1)
    ]
    return Catalog(filings, companies)


def test_issuer_omission_routes_without_requiring_a_pronoun():
    c = catalog()
    history = [{"turn_id": "prior", "user": "看北风实验室的去年的财报"}]
    decision = issuer_omission("营业利润和现金流各列一行", history, c)
    assert decision.requires_resolution
    assert decision.candidates == ("A1",) and decision.source_turn_id == "prior"
    assert issuer_omission("再看红杉实验室", history, c).reason == "issuer_already_named"
    assert issuer_omission("营业利润", history, c, topic_switch=True).reason == "topic_switch"
    assert not issuer_omission("利润是多少", [], c).requires_resolution
    switch = {"turn_id": "new-topic", "user": "换个话题", "interaction": "topic_switch"}
    assert not issuer_omission("营业利润", [*history, switch], c).requires_resolution


def test_competing_excluded_and_confirmed_issuer_context():
    c = catalog()
    history = [{"turn_id": "compare", "user": "比较北风实验室和红杉实验室"}]
    decision = issuer_omission("营业利润多少", history, c)
    assert decision.reason == "ambiguous_omitted_issuer"
    assert decision.candidates == ("A1", "B2")
    scope = ConfirmedContext(ticker="A1", excluded_tickers=["A1"])
    assert not issuer_omission("营业利润多少", history, c, scope).requires_resolution
    decision = issuer_omission("只看营业利润", history, c, ConfirmedContext(ticker="B2"))
    assert decision.candidates == ("B2",)
