import json
import os
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from lxml import html
from psycopg import sql

from finrag.agent.conversation import prepare_research_turn
from finrag.agent.conversation_planning import plan_conversation_request
from finrag.agent.planner import Catalog, CompanyScope, Need, PipelineConfig, Plan, Request
from finrag.agent.policy import PolicyStop, RunControl, RunPolicy, current_control
from finrag.agent.state import (
    Conversation,
    ConversationTurn,
    PendingClarification,
    TurnInput,
    TurnResult,
)
from finrag.core.config import ROOT, settings
from finrag.core.files import digest, read_jsonl
from finrag.core.models import Filing
from finrag.core.tracing import Trace
from finrag.financial.data_agent import select_tool
from finrag.financial.delivery import filing_scope, financial_deliveries, scoped_receipt
from finrag.financial.explanation import ExplanationHandoff, repeats_amount, review_explanation
from finrag.financial.facts import extract_facts, investing_ppe_purchase
from finrag.financial.supervisor_skill import (
    DataProposal,
    binds_metric,
    review_coverage,
    validate_delegation,
)
from finrag.financial.tools import (
    Receipt,
    Target,
    ToolCall,
    execute_tool,
    render_cash_flow_bridge,
    render_receipt,
    valid_receipt,
)
from finrag.financial.workflow import (
    Dispatch,
    FinancialTurnExecutor,
    ResearchProof,
    Work,
    choose_dispatch,
    compile_supervisor,
    join,
)
from finrag.serving.api import create_app
from finrag.serving.conversation_api import live_factory
from finrag.serving.conversations import ConversationRepository
from finrag.serving.resources import load_config, resources

CUTOFF = date(2026, 3, 1)


@pytest.fixture(scope="module")
def filings():
    return [Filing.model_validate(row) for path in (
        "data/sources.jsonl", "data/generalization/sources.jsonl",
    ) for row in read_jsonl(ROOT / path)]


@pytest.fixture(scope="module")
def facts(filings):
    files = {f.id: ROOT / "data/raw" / f"{f.id}.html" for f in filings}
    if not all(p.is_file() for p in files.values()):
        pytest.skip("published SEC originals required")
    return [row for f in filings for row in extract_facts(files[f.id].read_bytes(), f, filings)]


def tool(operation, metric, *targets):
    return ToolCall(operation=operation, metric=metric,
                    targets=[Target(ticker=t, year=y) for t, y in targets])


def test_supervisor_receipt_checks_fiscal_scope_units_formula_and_cutoff(facts):
    call = tool("difference", "gross_profit", ("AMD", 2025), ("AMD", 2024))
    receipt = execute_tool(call, facts, CUTOFF)
    assert len(receipt.values) == 1 and valid_receipt(call, receipt, CUTOFF)
    assert not valid_receipt(call, receipt, date(2025, 9, 1))
    assert not valid_receipt(call, receipt, CUTOFF, ("wrong-filing",))
    for patch in ({"unit": "%"}, {"formula": "A + B"}, {"value": Decimal(0)}):
        altered = receipt.model_copy(update={"values": [receipt.values[0].model_copy(update=patch)]})
        assert not valid_receipt(call, altered, CUTOFF)


def test_report_scope_pins_named_and_historical_filings_independently_of_fact_year(filings):
    catalog = Catalog(filings, [])
    old, new = [catalog.by_id[f"AMD_FY{year}"] for year in (2024, 2025)]
    scopes = SimpleNamespace(companies=[CompanyScope(ticker="AMD", source_mention="AMD", report_years=[2025])],
                             period_basis="mixed")
    request = Request(question="只用 AMD FY2025 的 10-K，查 FY24。", as_of=CUTOFF)
    context = SimpleNamespace(latest_focus_turn_id="older")
    assert filing_scope(request, context, catalog, scopes, {"AMD"}, ()) == ((new.id,), True)

    request = Request(question="Use the same annual report, but show the FY23 comparison column.", as_of=CUTOFF)
    from finrag.agent.state import ResolvedIntent

    prior = turn_for("AMD FY24 10-K")
    prior.status = "completed"
    context.latest_focus_turn_id = prior.id
    context.latest_focus = ResolvedIntent(question=prior.input.raw_message, tickers=["AMD"], fact_years=[2024])
    prior.result = TurnResult(outcome="answered", report_document_ids=[old.id], resolved_intent=context.latest_focus)
    assert filing_scope(request, context, catalog, scopes, {"AMD"}, (prior,)) == ((old.id,), True)
    assert filing_scope(request, context, catalog, scopes, {"AMD"}, ()) == ((), True)
    assert filing_scope(request.model_copy(update={"as_of": date(2025, 1, 1)}), context, catalog,
                        scopes, {"AMD"}, (prior,)) == ((), True)
    prior.result.error_code = "upstream_failure"
    assert filing_scope(request, context, catalog, scopes, {"AMD"}, (prior,)) == ((), True)


def test_join_requires_the_percentage_point_result_and_keeps_verified_rates(filings, facts):
    catalog = Catalog(filings, [])
    call = tool("gross_margin", None, ("AMD", 2024), ("AMD", 2025))
    plan = [Need(id="rates", description="Actual fiscal margins", source_quote="FY24 和 FY25 合并毛利率"),
            Need(id="change", description="Change in points", source_quote="相差多少个百分点")]
    docs = ("AMD_FY2025",)
    deliveries = financial_deliveries(call, plan, "source", docs, catalog, CUTOFF)
    dispatch = Dispatch(call, None, "test", report_ids=docs, deliveries=deliveries, strict_filing=True)
    turn = turn_for("FY24 和 FY25 合并毛利率，相差多少个百分点？")
    c = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    executor = FinancialTurnExecutor(SimpleNamespace(model=None), supervised=True)
    trace = Trace(turn.id, {})
    control = RunControl("run", RunPolicy(), provider_calls_enabled=False)
    work = Work(executor, prepare_research_turn(c, turn, []), turn, trace, control)

    without_change = execute_tool(call, facts, CUTOFF, docs)
    assert join(work, dispatch, without_change, None).outcome == "partial_answer"
    assert trace.data["stages"][-1]["outputs"]["data_deliveries"] == {"rates": "complete", "change": "missing"}
    complete = execute_tool(call, facts, CUTOFF, docs, rate_delta=True)
    assert valid_receipt(call, complete, CUTOFF, docs, rate_delta=True)
    assert not valid_receipt(call, without_change, CUTOFF, docs, rate_delta=True)
    answer = join(work, dispatch, complete, None)
    assert answer.outcome == "answered" and "+0.17 个百分点" in answer.answer
    assert "FY2025 10-K 比较列" in answer.answer and answer.report_document_ids == list(docs)

    wrong_version = execute_tool(call, facts, CUTOFF, rate_delta=True)
    bounded = join(work, dispatch, wrong_version, None)
    assert bounded.outcome == "partial_answer"
    assert "49.35%" not in bounded.answer and "个百分点" not in bounded.answer
    assert trace.data["stages"][-1]["outputs"]["data_deliveries"] == {"rates": "partial", "change": "missing"}


def test_per_need_receipt_checks_actual_metric_filing_and_unit(filings, facts):
    catalog = Catalog(filings)
    task = tool("lookup", "revenue", ("AMD", 2024), ("AMD", 2023))
    docs = ("AMD_FY2024",)
    asks = [
        Need(id="current", description="Current revenue", source_quote="FY24 revenue"),
        Need(id="comparative", description="Comparative revenue", source_quote="FY23 revenue"),
    ]
    deliveries = financial_deliveries(task, asks, "usd_billions", docs, catalog, CUTOFF)
    current, comparative = execute_tool(task, facts, CUTOFF, docs).values
    wrong_filing = execute_tool(tool("lookup", "revenue", ("AMD", 2023)), facts, CUTOFF, ("AMD_FY2023",)).values[0]
    wrong_metric = execute_tool(tool("lookup", "net_income", ("AMD", 2023)), facts, CUTOFF, docs).values[0]
    wrong_accession = comparative.model_copy(update={"operands": [
        comparative.operands[0].model_copy(update={"accession": "wrong-accession"}),
    ]})
    for bad_row in (wrong_filing, wrong_metric, wrong_accession, comparative.model_copy(update={"unit": "EUR"})):
        verified, statuses = scoped_receipt(deliveries, Receipt(values=[current, bad_row], missing=[]), "lookup")
        assert statuses == {"current": "complete", "comparative": "missing"}
        assert verified.values == [current]

    complete, statuses = scoped_receipt(deliveries, Receipt(values=[current, comparative], missing=[]), "lookup")
    assert statuses == {"current": "complete", "comparative": "complete"}
    assert complete.values == [current, comparative]

    profit_need = Need(id="profit", description="Net income", source_quote="FY23 净利润是多少")
    assert not financial_deliveries(task, [asks[0], profit_need], "source", docs, catalog, CUTOFF)


@pytest.mark.parametrize("primary", ["lookup", "difference"])
def test_explicit_change_cannot_be_downgraded_to_lookup(primary, filings):
    catalog = Catalog(filings)
    quote = "AMD FY2025 营收比 FY2024 多了多少？"
    request = Request(question=quote, as_of=CUTOFF)
    need = Need(id="change", description="Revenue difference", source_quote=quote)
    targets = (("AMD", 2025), ("AMD", 2024))
    alternate = "difference" if primary == "lookup" else "lookup"
    resolved = SimpleNamespace(
        data=DataProposal(tool=tool(primary, "revenue", *targets), need_ids=[need.id],
                          alternate=tool(alternate, "revenue", *targets)),
        retained_result_ids=[],
        intent=SimpleNamespace(metric="revenue", business_scope="consolidated", tickers=["AMD"],
                               fact_years=[2024, 2025], history_source_turn_ids=[]),
        research=SimpleNamespace(action="retrieve", needs=[need], period_basis="fact_fy", companies=[]),
    )
    assignment = validate_delegation(resolved, request, SimpleNamespace(latest_focus=None), catalog)
    assert assignment.task.operation == "difference" and assignment.alternate is None
    assert assignment.deliveries[0].operation == "difference"


@pytest.mark.parametrize(("metric", "question", "accepted"), [
    ("free_cash_flow", "按经营现金流减现金购置固定资产算今年自由现金流。", True),
    ("free_cash_flow", "拿经营活动现金流减现金买固定资产，给我看两年。", True),
    ("Free Cash Flow", "Use operating cash flow minus cash purchases of PP&E.", True),
    ("free_cash_flow", "按经营现金流减现金购置固定资产净额算。", False),
    ("free_cash_flow", "What free cash flow did they report?", False),
    ("fcf", "公司披露的自由现金流是多少？", False),
    ("fcf", "用经营现金流减现金购买固定资产（扣除出售及激励后）", False),
    ("free_cash_flow", "Calculate operating cash flow minus lease payments.", False),
])
def test_fcf_metric_alias_requires_the_same_user_formula(metric, question, accepted):
    assert binds_metric(metric, "fcf", question) is accepted


def test_join_requires_the_requested_cash_change_even_when_both_rows_are_present(filings, facts, monkeypatch):
    call = tool("fcf", None, ("AMD", 2023), ("AMD", 2024))
    question = "AMD FY24 对比 FY23，经营现金流减现金购建固定资产支出，自由现金流差额是多少？"
    docs = ("AMD_FY2024",)
    needs = [Need(id="change", description="Annual proxy delta", source_quote=question)]
    deliveries = financial_deliveries(call, needs, "source", docs, Catalog(filings), CUTOFF)
    assert deliveries[0].reduction == "difference"
    dispatch = Dispatch(call, None, "test", report_ids=docs, deliveries=deliveries, strict_filing=True)
    turn = turn_for(question)
    c = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    executor = FinancialTurnExecutor(SimpleNamespace(model=None), supervised=True)
    trace = Trace(turn.id, {})
    work = Work(executor, prepare_research_turn(c, turn, []), turn, trace,
                RunControl("run", RunPolicy(), provider_calls_enabled=False))
    annual_only = execute_tool(call, facts, CUTOFF, docs)
    assert join(work, dispatch, annual_only, None).outcome != "answered"
    receipt = execute_tool(call, facts, CUTOFF, docs, reduction=dispatch.reduction)
    assert receipt.values[-1].direction == "increase"
    answer = join(work, dispatch, receipt, None)
    assert answer.outcome == "answered" and "代理值增加" in answer.answer and "+1,284" in answer.answer
    monkeypatch.setattr("finrag.financial.workflow.render_receipt", lambda *a, **kw: render_receipt(annual_only))
    assert join(work, dispatch, receipt, None).outcome == "partial_answer"
    assert trace.data["stages"][-1]["outputs"]["data_deliveries"] == {"change": "partial"}


def test_cash_flow_bridge_renders_verified_operands_and_rejects_unmatched_years(facts):
    call = tool("fcf", None, ("AMD", 2024), ("AMD", 2023))
    receipt = execute_tool(call, facts, CUTOFF, ("AMD_FY2024",))
    assert valid_receipt(call, receipt, CUTOFF)
    rendered = render_receipt(receipt)
    assert "经营现金流 3,041 − 现金购置 636" in rendered
    assert "经营现金流 1,667 − 现金购置 546" in rendered
    bridge = render_cash_flow_bridge(receipt)
    assert "经营现金流 +1,374" in bridge and "现金购建固定资产支出 +90" in bridge
    assert "自由现金流代理值 +1,284" in bridge
    nonadjacent = tool("fcf", None, ("AMD", 2024), ("AMD", 2022))
    assert render_cash_flow_bridge(execute_tool(nonadjacent, facts, CUTOFF, ("AMD_FY2024",))) is None


@pytest.mark.parametrize(("section", "label", "accepted"), [
    ("Investing activities", "Purchases of property, plant, and equipment", True),
    ("Investing activities", "Purchases of property and equipment, net of proceeds", False),
    ("Investing activities", "Purchases of property and equipment and intangible assets", False),
    ("Financing activities", "Purchases of property and equipment", False),
])
def test_broad_productive_assets_tag_requires_gross_ppe_cash_flow_row(section, label, accepted):
    statement = html.fromstring(
        "<table><tr><td>Net cash provided by (used in) operating activities</td></tr>"
        f"<tr><td>{section}:</td></tr><tr><td>{label}</td>"
        "<td><ix:nonfraction>15</ix:nonfraction></td></tr></table>"
    )
    node = next(n for n in statement.iter() if n.tag == "ix:nonfraction")
    assert investing_ppe_purchase(node) is accepted


def test_optional_productive_asset_extraction_without_source_archive(filings):
    template = next(f for f in filings if f.period_end == "2025-12-31" and f.form == "10-K")
    raw = f"""
    <html xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"
          xmlns:gaap="http://fasb.org/us-gaap/2025"
          xmlns:currency="http://www.xbrl.org/2003/iso4217">
      <xbrli:unit id="dollar"><xbrli:measure>currency:USD</xbrli:measure></xbrli:unit>
      <xbrli:context id="year"><xbrli:identifier>{template.cik}</xbrli:identifier>
        <xbrli:startdate>2025-01-01</xbrli:startdate><xbrli:enddate>2025-12-31</xbrli:enddate>
      </xbrli:context>
      <table><tr><td>Net cash provided by operating activities</td><td>
        <ix:nonfraction id="ocf" name="gaap:NetCashProvidedByUsedInOperatingActivities"
          contextref="year" unitref="dollar">900</ix:nonfraction></td></tr>
        <tr><td>Investing activities:</td></tr><tr><td>Purchases of property and equipment</td><td>
        <ix:nonfraction id="capex" name="gaap:PaymentsToAcquireProductiveAssets"
          contextref="year" unitref="dollar">300</ix:nonfraction></td></tr></table>
    </html>""".encode()
    filing = template.model_copy(update={"sha256": digest(raw)})
    base = extract_facts(raw, filing, [filing])
    extended = extract_facts(raw, filing, [filing], allow_productive_assets=True)
    assert [x.metric for x in base] == ["operating_cash_flow"]
    assert extended[:-1] == base
    assert (extended[-1].metric, extended[-1].value, extended[-1].anchor) == ("cash_ppe", 300, "capex")


def test_extended_fact_extractor_preserves_original_and_adds_pinned_cash_purchase(filings):
    filing = next(filing for filing in filings if filing.id == "AMZN_FY2025")
    source = ROOT / "data/raw" / f"{filing.id}.html"
    if not source.exists():
        pytest.skip("requires the original SEC filing from the expansion corpus")
    raw = source.read_bytes()
    original = extract_facts(raw, filing, filings)
    extended = extract_facts(raw, filing, filings, allow_productive_assets=True)
    assert [row for row in extended if row.concept != "PaymentsToAcquireProductiveAssets"] == original
    purchases = {row.fact_fy:row for row in extended if row.metric == "cash_ppe"}
    assert purchases[2025].value == 131_819_000_000
    assert purchases[2024].value == 82_999_000_000
    assert purchases[2025].anchor != purchases[2024].anchor


def test_actual_period_currency_cutoff_and_amendment(facts):
    call = tool("lookup", "gross_profit", ("NVDA", 2025))
    assert not execute_tool(call, facts, date(2025, 2, 25)).values
    result, = execute_tool(call, facts, date(2025, 2, 26)).values
    fact, = result.operands
    assert (result.value, result.unit, fact.end, fact.scale) == (
        97_858_000_000, "USD", date(2025, 1, 26), 6,
    )
    assert fact.anchor and fact.accession
    rev = tool("lookup", "revenue", ("AMD", 2025))
    amendment = ("AMD_FY2025_A_0000002488-26-000021",)
    assert not execute_tool(rev, facts, CUTOFF, amendment).values
    original, = execute_tool(rev, facts, CUTOFF, ("AMD_FY2025",)).values
    assert original.value == 34_639_000_000
    assert all(f.form == "10-K" for f in original.operands)


def test_filing_year_is_independent_of_actual_period_and_scale(facts):
    row, = execute_tool(tool("lookup", "revenue", ("MU", 2026)), facts, date(2026, 10, 9)).values
    fact, = row.operands
    assert (fact.end - fact.start).days == 370
    assert fact.value == Decimal(fact.displayed.replace(",", "")).scaleb(fact.scale)
    older, = execute_tool(
        tool("lookup", "revenue", ("AMD", 2024)), facts, CUTOFF, ("AMD_FY2025",),
    ).values
    assert older.value == 25_785_000_000 and older.operands[0].basis == "comparative_annual"


def test_contiguous_comparative_year_is_pinned_to_its_actual_filing(facts):
    call = tool("difference", "gross_profit", ("MU", 2024), ("MU", 2023))
    before = execute_tool(call, facts, date(2024, 10, 3), ("MU_FY2024",))
    after = execute_tool(call, facts, date(2024, 10, 4), ("MU_FY2024",))
    assert not before.values
    row, = after.values
    assert row.value == 7_029_000_000
    assert row.operands[1].end == date(2023, 8, 31)
    assert row.operands[1].basis == "comparative_annual"
    assert row.operands[1].document_id == "MU_FY2024"


def test_lookup_keeps_its_value_when_requested_comparative_fact_cannot_verify(facts):
    call = tool("lookup", "net_income", ("AMD", 2025))
    filings = ("AMD_FY2025",)
    receipt = execute_tool(call, facts, CUTOFF, filings, compare_previous=True)
    previous = receipt.previous
    assert previous and previous.fact_fy == 2024 and valid_receipt(
        call, receipt, CUTOFF, filings, compare_previous=True,
    )
    assert not valid_receipt(call, receipt, CUTOFF, filings)
    for patch in (
        {"currency": "EUR"}, {"document_hash": "wrong"}, {"accession": "wrong"},
        {"end": date(2024, 12, 27), "start": date(2023, 12, 31)}, {"filed": date(2026, 3, 2)},
    ):
        invalid = receipt.model_copy(update={"previous": previous.model_copy(update=patch)})
        assert not valid_receipt(call, invalid, CUTOFF, filings, compare_previous=True)
    conflict = previous.model_copy(update={"value": previous.value + 1, "anchor": "conflicting"})
    incomplete = execute_tool(call, [*facts, conflict], CUTOFF, filings, compare_previous=True)
    assert incomplete.previous is None and incomplete.values == receipt.values


def test_conflicts_are_not_resolved_by_recency_and_formulas_preserve_sources(facts):
    call = tool("fcf", None, ("AMD", 2025))
    result, = execute_tool(call, facts, CUTOFF).values
    assert result.value == 6_735_000_000 and len(result.operands) == 2
    assert not execute_tool(tool("fcf", None, ("AMZN", 2025)), facts, CUTOFF).values
    cash = result.operands[0]
    # A later incompatible disclosure may be a restatement. Do not choose it implicitly.
    conflict = cash.model_copy(update={"basis": "amended_annual", "value": cash.value + 1})
    receipt = execute_tool(call, [*facts, conflict], CUTOFF)
    assert not receipt.values and "conflicting_eligible_disclosures" in receipt.missing[0]
    alternate_currency = result.operands[1].model_copy(update={"currency": "EUR"})
    mismatch = execute_tool(call, [cash, alternate_currency], CUTOFF)
    assert not mismatch.values and "incompatible_currency" in mismatch.missing[0]
    delta, = execute_tool(tool("difference", "revenue", ("AMD", 2025), ("AMD", 2024)), facts, CUTOFF).values
    assert delta.value == 8_854_000_000


def turn_for(question, *, sequence=1, conversation_id="session"):
    return ConversationTurn(
        id=f"turn-{sequence}", conversation_id=conversation_id, sequence=sequence,
        input=TurnInput(client_key=f"user-{sequence}", expected_revision=sequence - 1, raw_message=question),
        started_at="2026-03-01T00:00:00Z",
    )


class LocalResearch:
    def __init__(self, catalog, *, rejected_issuer=None):
        self.store = SimpleNamespace(catalog=lambda: catalog)
        self.config = SimpleNamespace(pipeline=PipelineConfig())
        self.queries = []
        self.plan = None
        self.rejected_issuer = rejected_issuer

    def __call__(self, prepared, turn, trace, control):
        self.queries.append(prepared.request.question)
        if prepared.explanation_only:
            self.plan = prepared.plan
            trace.data["runtime_evidence"] = [
                {"citation": f"E{i}", "document_id": f"{ticker}_FY2025"}
                for i, ticker in enumerate(("AMD", "MU"), 1)
            ]
            trace.data["generation"] = {"structured_answer": {
                "sections": [
                    {"need_id": "n1", "status": "supported", "answer": (
                        "合并营收为346.39亿美元[E1]。报告归因于产品组合改善[E1]。"
                    ), "missing_evidence": ["未披露未要求的市场份额"]},
                    {"need_id": "n2", "status": "supported", "answer": (
                        f"报告归因于制造成本降低[{'E1' if self.rejected_issuer else 'E2'}]。"
                    ), "missing_evidence": []},
                ],
                "limitations": ["未披露要求范围外的分部资料"],
            }}
        return TurnResult(outcome="answered", answer="Fixed filing explanation.", route="retrieve_full")


@pytest.mark.parametrize("mode", (
    "independent", "dependent", "fused", "wrong_year", "unsupported_metric", "select", "select_unclear", "change",
    "change_no_prior", "combined_need",
))
def test_model_supervisor_routes_scoped_tasks_and_reuses_the_plan(mode, filings, facts, monkeypatch, tmp_path):
    import finrag.financial.workflow as flow

    monkeypatch.setattr(flow, "ROOT", tmp_path)
    selects = mode in {"select", "select_unclear"}
    numeric = "AMD FY2025 和 FY2024 营收怎么看差别" if selects else "AMD FY2025 这一年卖了多少钱"
    change = mode in {"change", "change_no_prior"}
    qualitative = "Can you explain the change" if change else "年报对出口许可证披露了哪些限制"
    question = f"{numeric}？{qualitative}？"
    receipt = {
        "intent": {"question": question, "tickers": ["AMD"], "fact_years": [2025],
                   "metric": "revenue", "business_scope": "consolidated"},
        "retained_result_ids": [],
        "research": {
            "action": "retrieve", "as_of": CUTOFF.isoformat(), "period_basis": "fact_fy",
            "companies": [{"ticker": "AMD", "source_mention": "AMD", "report_years": [2025]}],
            "needs": [{"id": "amount", "description": "Annual revenue", "source_quote": numeric},
                      {"id": "disclosure", "description": "Export license restrictions", "source_quote": qualitative}],
            "tasks": [
                {"id": "lookup", "need_ids": ["amount"], "tickers": ["AMD"],
                 "dense_queries": ["annual consolidated revenue"], "keywords": ["total net revenue"]},
                {"id": "risk", "need_ids": ["disclosure"], "tickers": ["AMD"],
                 "dense_queries": ["export licenses annual disclosure"], "keywords": ["license restrictions"]},
            ],
            "period_interpretation": "AMD FY2025 as requested",
            "temporal_scope": {"analysis_period": "FY2025", "source": "user_question",
                               "source_quote": "FY2025", "rationale": "Explicit fiscal year"},
        },
        "data": {
            "tool": {"operation": "lookup", "metric": "revenue",
                     "targets": [{"ticker": "AMD", "year": 2024 if mode == "wrong_year" else 2025}]},
            "need_ids": ["amount"], "research_depends_on_data": mode == "dependent",
        },
    }
    if mode == "fused":
        receipt["research"]["tasks"] = [{
            "id": "combined", "need_ids": ["amount", "disclosure"], "tickers": ["AMD"],
            "dense_queries": ["revenue, license restrictions"], "keywords": ["annual disclosures"],
        }]
    if mode == "unsupported_metric":
        receipt["data"]["tool"]["metric"] = "operating_income"
    if mode == "combined_need":
        receipt["research"]["needs"][0]["source_quote"] = (
            f"{numeric}，并解释它变化的原因"
        )
        question = receipt["research"]["needs"][0]["source_quote"] + f"。{qualitative}？"
        receipt["intent"]["question"] = question
    if selects:
        receipt["intent"]["fact_years"] = [2025, 2024]
        receipt["research"]["companies"][0]["report_years"] = [2025, 2024]
        receipt["data"]["tool"]["targets"].append({"ticker": "AMD", "year": 2024})
        receipt["data"]["alternate"] = {**receipt["data"]["tool"], "operation": "difference"}
    delegates = mode not in {"wrong_year", "unsupported_metric", "select_unclear", "combined_need"}
    events = []

    def generate(messages, **kwargs):
        events.append(kwargs["purpose"])
        if kwargs["purpose"] == "data_tool_selection":
            return {"answer": json.dumps({"selection": "alternate" if mode == "select" else "unclear"}),
                    "finish_reason": "stop"}
        assert kwargs["purpose"] == "supervisor_planning" and "response_contract" in messages[1]["content"]
        return {"answer": json.dumps(receipt), "finish_reason": "stop"}

    class Research:
        config = load_config(ROOT / "configs/conversation-memory-evaluation.json")
        store = SimpleNamespace(catalog=lambda: Catalog(filings))
        model = SimpleNamespace(generate=generate)

        def __call__(self, prepared, turn, trace, control):
            events.append("research")
            assert prepared.supervisor_resolution is not None
            assert prepared.explanation_only == delegates
            plan = prepared.supervisor_resolution.research
            assert [need.id for need in plan.needs] == (
                ["disclosure"] if delegates else ["amount", "disclosure"]
            )
            if mode == "fused":
                assert plan.tasks[0].dense_queries == ["AMD FY2025 Export license restrictions"]
            trace.data["runtime_evidence"] = [{"citation": "E1", "document_id": "AMD_FY2025"}]
            trace.data["generation"] = {"structured_answer": {"sections": [{
                "need_id": "disclosure", "status": "supported", "answer": "报告披露许可证限制[E1]。",
            }]}}
            return TurnResult(outcome="answered", answer="报告披露许可证限制[E1]。")

    def read(*_):
        events.append("data")
        return [fact for fact in facts if fact.fact_fy != 2024] if mode == "change_no_prior" else facts

    executor = FinancialTurnExecutor(Research(), supervised=True, parallel_reader=read)
    monkeypatch.setattr(executor, "read", read)
    conversation = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    turn = turn_for(question)
    prepared = prepare_research_turn(conversation, turn, [])
    if mode == "independent":
        research_receipt = {k: v for k, v in receipt.items() if k != "data"}
        plan_conversation_request(
            prepared.request, prepared.planning_context, Catalog(filings), Research.config.pipeline,
            SimpleNamespace(generate=lambda *a, **k: {
                "answer": json.dumps(research_receipt), "finish_reason": "stop",
            }),
            tmp_path / "data/cache/plans", group_scope=Research.config.group_scope_planning,
        )
    trace, control = Trace(turn.id, {}), RunControl("run", RunPolicy(), provider_calls_enabled=False)
    from finrag.agent.policy import bind_control

    with bind_control(control):
        result = executor(prepared, turn, trace, control)
    stages = {stage["name"]: stage for stage in trace.data["stages"]}
    assert control.provider_calls == 0 and control.model_calls == (2 if selects else 1)
    assert result.outcome == ("partial_answer" if mode == "change_no_prior" else "answered")
    assert events.count("supervisor_planning") == events.count("research") == 1
    if not delegates:
        assert "data" not in events
        assert stages["supervisor"]["outputs"]["route"] == (
            "data_then_research" if selects else "research"
        )
    else:
        assert ("8,854" if selects else "34,639") in result.answer and "许可证限制" in result.answer
        assert stages["supervisor"]["outputs"]["data_need_ids"] == ["amount"]
        assert stages["supervisor"]["outputs"]["schedule"] == (
            "serial" if mode == "dependent" or selects else "parallel"
        )
        if change:
            data = stages["financial_data"]
            assert data["inputs"]["compare_previous"] and events.count("data") == 1
            status = stages["financial_join"]["outputs"]["annual_amount_comparison"]
            if mode == "change":
                assert data["outputs"]["previous"]["fact_fy"] == 2024
                assert "合并营收较 FY2024增加" in result.answer and status == "source_verified"
            else:
                assert data["outputs"]["previous"] is None
                assert "上一财年比较金额未能核实" in result.answer and status == "unverified"
        else:
            assert stages["financial_data"]["outputs"]["previous"] is None
        if mode == "dependent":
            assert events == ["supervisor_planning", "data", "research"]


@pytest.mark.parametrize(("path", "calls"), [
    ("evidence", 0), ("cache", 0), ("edition_cache", 1), ("model", 1), ("recovered", 2), ("rejected", 2), ("wrong_scope", 2),
])
def test_research_only_turn_uses_a_second_plan_only_after_rejection(path, calls, filings, monkeypatch, tmp_path):
    import finrag.financial.workflow as flow
    from finrag.agent.policy import bind_control

    monkeypatch.setattr(flow, "ROOT", tmp_path)
    question = "What does AMD FY2025 disclose about export licenses?"
    if path == "cache":
        filings = [f for f in filings if f.form == "10-K"]
    if path == "edition_cache":
        assert {f.form for f in filings if f.ticker == "AMD" and f.fiscal_year == 2025} == {"10-K", "10-K/A"}
    conversation = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    turn = turn_for(question)
    prepared = prepare_research_turn(conversation, turn, [])
    catalog = Catalog(filings)
    config = load_config(ROOT / "configs/conversation-memory-evaluation.json")
    reply = {
        "intent": {"question": question, "tickers": ["AMD"], "fact_years": [2025]},
        "retained_result_ids": [],
        "research": {
            "action": "retrieve", "as_of": CUTOFF.isoformat(), "period_basis": "report_fy",
            "companies": [{"ticker": "AMD", "source_mention": "AMD", "report_years": [2025]}],
            "needs": [{"id": "disclosure", "description": "export licenses", "source_quote": question}],
            "tasks": [{"id": "risk", "need_ids": ["disclosure"], "tickers": ["AMD"],
                       "dense_queries": ["export licenses"], "keywords": ["licenses"]}],
            "period_interpretation": "AMD FY2025 as requested",
            "temporal_scope": {"analysis_period": "FY2025", "source": "user_question",
                               "source_quote": "FY2025", "rationale": "Explicit fiscal year"},
        },
    }
    expected = TurnResult(outcome="answered", answer="Verified filing disclosure.")

    class Research(LocalResearch):
        def __call__(self, prepared, turn, trace, control):
            assert path in {"cache", "edition_cache", "model", "recovered"} and prepared.supervisor_resolution is not None
            assert not prepared.explanation_only
            return expected

        def record_inputs(self, prepared, trace):
            pass

        def try_reuse(self, prepared, turn, trace, control):
            return expected if path == "evidence" else None

    purposes = []

    def generate(*_, purpose, **kwargs):
        purposes.append(purpose)
        if path == "rejected" or (path in {"recovered", "wrong_scope"} and purpose == "supervisor_planning"):
            return {"answer": "invalid", "finish_reason": "stop"}
        candidate = json.dumps(reply)
        if path == "wrong_scope" and purpose == "query_planning":
            candidate = candidate.replace("AMD", "MU")
        return {"answer": candidate, "finish_reason": "stop"}

    research = Research(catalog)
    research.config, research.model = config, SimpleNamespace(generate=generate)
    if path in {"cache", "edition_cache"}:
        plan_conversation_request(
            prepared.request, prepared.planning_context, catalog, config.pipeline, research.model,
            tmp_path / "data/cache/plans", group_scope=config.group_scope_planning,
        )
    trace, control = Trace(turn.id, {}), RunControl("run", RunPolicy(), provider_calls_enabled=False)
    with bind_control(control):
        result = FinancialTurnExecutor(research, supervised=True)(prepared, turn, trace, control)
    assert control.model_calls == calls and control.provider_calls == 0
    stages = {s["name"]: s for s in trace.data["stages"]}
    assert stages["financial_plan"]["outputs"]["planning"]["decision"] == {
        "evidence": "verified_history_reuse", "cache": "validated_research_cache", "model": "accepted_research_plan",
        "edition_cache": "accepted_research_plan",
        "recovered": "accepted_research_recovery", "rejected": "proposal_rejected_without_verified_plan",
        "wrong_scope": "proposal_rejected_without_verified_plan",
    }[path]
    if calls == 2:
        assert purposes == ["supervisor_planning", "query_planning"]
        assert control.repairs["planner"] == 1
    if path in {"rejected", "wrong_scope"}:
        assert result.error_code == "financial_plan_rejected"
    else:
        assert result.answer == expected.answer


@pytest.mark.parametrize("choice", ("primary", "alternate", "unclear", "unregistered"))
def test_data_model_selects_only_offered_tools(choice):
    primary = tool("lookup", "revenue", ("AMD", 2025), ("AMD", 2024))
    alternate = tool("difference", "revenue", ("AMD", 2025), ("AMD", 2024))
    delegation = SimpleNamespace(objective="How much did revenue change?", task=primary, alternate=alternate)
    captured = []

    def generate(messages, **kwargs):
        captured.append(json.loads(messages[-1]["content"]))
        assert kwargs["purpose"] == "data_tool_selection" and kwargs["max_tokens"] == 96
        return {"answer": json.dumps({"selection": choice}), "finish_reason": "stop"}

    assert select_tool(delegation, SimpleNamespace(generate=generate)) == {
        "primary": primary, "alternate": alternate,
    }.get(choice)
    assert len(captured) == 1 and set(captured[0]) == {"objective", "primary", "alternate"}


@pytest.mark.parametrize("verdict,expected", [(["why"], {"why"}), (["outside"], set())])
def test_supervisor_coverage_review_cannot_promote_an_unassigned_need(verdict, expected):
    handoff = SimpleNamespace(plan=SimpleNamespace(needs=[
        Need(id="why", description="Disclosed drivers of a margin change", source_quote="Why did it change?"),
    ]))
    draft = {"structured_answer": {"sections": [
        {"need_id": "why", "missing_evidence": ["The exact contribution of each factor"]},
    ]}}

    def generate(messages, **kwargs):
        assert kwargs["purpose"] == "supervisor_coverage_review"
        data = json.loads(messages[1]["content"])
        assert data["review"][0]["cited_findings"].endswith("[E1]")
        return {"answer": json.dumps({"covered_need_ids": verdict}), "finish_reason": "stop"}

    assert review_coverage(
        "Why did it change?", handoff, draft, {"why": "The filing discloses higher costs[E1]"},
        ["why"], SimpleNamespace(generate=generate),
    ) == expected


def explanation_fixture(question, answer, *, metric="gross_profit"):
    plan = Plan(
        action="retrieve", as_of=CUTOFF, period_basis="report_fy", period_interpretation="FY2025",
        companies=[{"ticker": "ORBIT", "source_mention": "ORBIT", "report_years": [2025]}],
        needs=[{"id": "why", "description": "Explain the change", "source_quote": question}],
        tasks=[{"id": "disclosure", "need_ids": ["why"], "tickers": ["ORBIT"],
                "dense_queries": ["annual change"], "keywords": ["change"]}],
    )
    handoff = ExplanationHandoff(plan, {"why": frozenset({"ORBIT_FY2025"})},
                                 {"why": ((Decimal(100_000_000), "USD"),)}, metric)
    return handoff, {"structured_answer": {"sections": [
        {"need_id": "why", "status": "supported", "answer": answer},
    ]}}


def test_same_number_does_not_delete_explanatory_or_unrelated_findings():
    statements = (
        "公司合并净利润为1亿美元[E1]。",
        "Consolidated net income was $100 million[E1].",
        "库存为1亿美元[E1]。",
        "合并净利润为1亿欧元[E1]。",
        "公司净利润为1亿美元，管理层提到交付量提高[E1]。",
        "合并净利润从上一年的9000万美元增至1亿美元[E1]。",
        "合并净利润为1亿美元[E2]。",
    )
    handoff, draft = explanation_fixture("Explain the disclosed drivers.", "\n".join(statements), metric="net_income")
    evidence = [
        {"citation": "E1", "document_id": "ORBIT_FY2025"},
        {"citation": "E2", "document_id": "OUTSIDE_FY2025"},
    ]
    _, missing, kept, audit = review_explanation(handoff, draft, evidence)
    assert kept == list(statements[2:-1])
    assert audit["discarded_data_value_sentences"] == 2
    assert audit["citation_scope_conflicts"] == missing == ["why"]


def test_independent_disclosure_omits_unrequested_comparative_bridge_and_preserves_citations():
    handoff, draft = explanation_fixture(
        "Why did the filing describe electricity demand as a constraint?",
        "电力依赖本地供应[E1]；并网时间受地区影响[E1]；"
        "公司扩张需要新变电站[E1]；采购合同延长了前置期[E1]。",
        metric="net_income",
    )
    evidence = [{
        "citation": "E1", "document_id": "ORBIT_FY2025", "ticker": "ORBIT", "fiscal_year": 2025,
        "period_end": "2025-12-31", "filed_at": "2026-01-30",
        "text": "Consolidated Statements of Operations\n| Year Ended\n| December 31, 2025 | December 31, 2024\n"
                "| (in millions of USD)\nOperating income | 140 | 90\n"
                "Income tax provision (benefit) | (10) | 20\nNet income | 100 | 70\n",
    }]
    findings, missing, statements, audit = review_explanation(
        handoff, draft, evidence, allow_comparison=False,
    )
    assert not missing and len(statements) == 4
    assert findings["why"].count("[E1]") == len(statements)
    assert "verified_comparisons" not in audit


def test_cash_proxy_handoff_keeps_relevant_cited_explanation_and_does_not_repeat_company_fcf():
    handoff, draft = explanation_fixture(
        "Explain the change using cash purchases.",
        "按公司口径，自由现金流为 12 亿元[E1]。\n"
        "- 设备采购增长主要反映基础设施投资[E2]。\n"
        "- 管理层也提到了仓储设施扩张[E3]。",
        metric="fcf",
    )
    evidence = [
        {"citation": f"E{i}", "document_id": "ORBIT_FY2025"} for i in range(1, 4)
    ]
    scoped = replace(handoff, cash_proxy_only=True)
    findings, missing, _, audit = review_explanation(scoped, draft, evidence)
    assert missing == [] and audit["discarded_alternate_cash_flow_sentences"] == 1
    assert findings["why"] == (
        "- 设备采购增长主要反映基础设施投资[E2]。\n- 管理层也提到了仓储设施扩张[E3]。"
    )
    broader, *_ = review_explanation(handoff, draft, evidence)
    assert "自由现金流为 12 亿元" in broader["why"]


IMPACT_SOURCE = (
    "The net effect on operating margin from higher freight costs was an unfavorable impact of 2.4 percentage points; "
    "the effect was concentrated in the second half."
)


def test_explanation_can_quote_a_unique_source_driver_but_cannot_invent_an_effect():
    line = ("Gross margin rose due to higher prices, partially offset by a $35 million charge "
            "under the U.S. permit rules on ZR77 shipments.")
    claim = "售价上涨[E1]；抵消项是与 ZR77 相关的 0.35 亿美元支出[E1]。该笔金额以净额披露[E1]。"
    handoff, draft = explanation_fixture("毛利率为什么变化？", claim)
    source = {"citation": "E1", "document_id": "ORBIT_FY2025", "text": line}
    accepted, missing, _, audit = review_explanation(handoff, draft, [source])
    assert not missing and f"“{line}”[E1]" in accepted["why"]
    assert "抵消项是" not in accepted["why"]
    assert audit["source_recoveries"] == [{"need_id": "why", "source": "E1", "kind": "filing_driver"}]
    for bad in [line.replace("35", "350"), line.replace("$35", "€35"), line.replace("ZR77", "ZR71"),
                line.replace("Gross margin", "Financing costs"), line + " " + line.replace("prices", "volume")]:
        accepted, _, _, audit = review_explanation(handoff, draft, [{**source, "text": bad}])
        assert "source_recoveries" not in audit and "该笔金额" not in accepted["why"]
        assert audit["discarded_unverified_attributions"] == {"why": 1}
    required, _ = explanation_fixture("请量化 ZR77 对毛利率的影响。", claim)
    _, missing, _, audit = review_explanation(required, draft, [source])
    assert missing == ["why"] and audit["required_explanation_gaps"]


def test_source_antecedent_is_an_exact_quote_never_an_inferred_citation():
    prior = "The company measures returns at estimated recovery value."
    next_line = "This method considers costs of planned product disposal."
    handoff, draft = explanation_fixture(
        "政策是怎样的？", "模型自己推断的政策；考虑了计划处置（planned product disposal）[E1]。"
    )
    source = {"citation": "E1", "document_id": "ORBIT_FY2025", "text": prior + " " + next_line}
    accepted, _, _, audit = review_explanation(handoff, draft, [source])
    assert f"“{prior}”[E1]" in accepted["why"] and "自己推断" not in accepted["why"]
    assert audit["source_recoveries"][0]["kind"] == "source_antecedent"
    for bad in [prior + "\n\n" + next_line, prior + " " + next_line.replace("planned", "future"),
                prior.replace("The", "This") + " " + next_line, prior.replace("value", "$45") + " " + next_line]:
        _, _, _, audit = review_explanation(handoff, draft, [{**source, "text": bad}])
        assert "source_recoveries" not in audit


@pytest.mark.parametrize(("claim", "accepted"), [
    (f"“{IMPACT_SOURCE}”[E1]。", True),
    (f"“{IMPACT_SOURCE.replace('2.4', '2.5')}”[E1]。", False),
    ("价格和运费改变；两者净影响为下降2.4个百分点[E1]。", False),
    ("2.4个百分点全部归因于折扣[E1]。", False),
    ("Promotions contributed 2.4 percentage points [E1].", False),
    ("“The net effect on operating margin was 2.4 percentage points.”[E1]。", False),
])
def test_mixed_quantified_attribution_needs_a_whole_scoped_quote(claim, accepted):
    answer = "管理层披露运费上涨[E1]。" + claim
    handoff, draft = explanation_fixture("请量化运费的贡献。", answer)
    evidence = [{"citation": "E1", "document_id": "ORBIT_FY2025",
                 "text": "Higher freight costs were disclosed. " + IMPACT_SOURCE
                 + " The net effect on operating margin was 2.4 percentage points."}]
    findings, missing, _, audit = review_explanation(handoff, draft, evidence)
    assert findings["why"].startswith("管理层披露运费上涨[E1]")
    assert ("2.4" in findings["why"]) == accepted
    assert missing == ([] if accepted else ["why"])
    assert bool(audit["required_explanation_gaps"]) is not accepted


def test_mixed_join_does_not_waive_a_required_quantitative_gap(monkeypatch):
    import finrag.financial.workflow as flow

    question = "请量化运费的贡献。"
    answer = "管理层披露运费上涨[E1]。运费拖累经营利润率2.4个百分点[E1]。"
    handoff, draft = explanation_fixture(question, answer)
    turn = turn_for(question)
    c = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    executor = FinancialTurnExecutor(SimpleNamespace(model=None), supervised=True)
    trace = Trace(turn.id, {})
    control = RunControl("run", RunPolicy(), provider_calls_enabled=False)
    work = Work(executor, prepare_research_turn(c, turn, []), turn, trace, control)
    monkeypatch.setattr(flow, "review_coverage", lambda *_: pytest.fail("cannot waive a required gap"))
    result = join(
        work, Dispatch(tool("lookup", "gross_profit", ("ORBIT", 2025)), question, "fixture"),
        Receipt(values=[], missing=["unavailable fixture"]),
        TurnResult(outcome="answered", answer=answer), handoff,
        proof=ResearchProof(draft, [{"citation": "E1", "document_id": "ORBIT_FY2025", "text": IMPACT_SOURCE}]),
        model_review=True,
    )
    assert result.outcome == "partial_answer"
    assert "2.4" not in result.answer and "量化归因缺少可核验" in result.answer


@pytest.mark.parametrize(("scope", "drafted_direction", "expected"), [
    ("eligible", "分部经营利润下降", "增加"),
    ("eligible", "合并经营利润下降", "增加"),
    ("eligible", "合并经营利润增加", "增加"),
    ("other_company", "分部经营利润上升", None),
    ("after_cutoff", "分部经营利润上升", None),
    ("wrong_value", "分部经营利润上升", None),
])
def test_mixed_income_change_verifies_operating_direction_from_the_comparable_table(scope, drafted_direction, expected):
    question = "Explain the change in annual net income."
    handoff, draft = explanation_fixture(question, f"管理层披露收入增加[E1]。{drafted_direction}[E1]。", metric="net_income")
    text = (
        "Consolidated Statements of Operations\n"
        "| Year Ended\n"
        "| December 31, 2025 | December 31, 2024\n"
        "| (in millions of USD)\n"
        "Operating income | 140 | 90\n"
        "Income tax provision (benefit) | (10) | 20\n"
        f"Net income | {'101' if scope == 'wrong_value' else '100'} | 70\n"
    )
    evidence = [{"citation": "E1", "document_id": "ORBIT_FY2025", "fiscal_year": 2025,
                 "ticker": "OTHER" if scope == "other_company" else "ORBIT", "period_end": "2025-12-31",
                 "filed_at": "2026-03-02" if scope == "after_cutoff" else "2026-01-30", "text": text}]
    findings, _, _, audit = review_explanation(handoff, draft, evidence)
    if expected:
        assert findings["why"].count("合并经营利润") == 1
        assert "增加" in findings["why"] and "所得税由上年的费用变为本年的税项收益" in findings["why"]
        assert bool(audit["corrected_operating_directions"]) == (drafted_direction == "合并经营利润下降")
    else:
        assert "verified_comparisons" not in audit


@pytest.mark.parametrize(("statement", "already_delivered", "conflict"), [
    ("合并利润表显示经营利润由0.9亿美元升至1.4亿美元", True, False),
    ("Consolidated operating income rose from $90 million to $140 million", True, False),
    ("分部经营利润由0.9亿美元升至1.4亿美元", False, False),
    ("合并利润表显示经营利润由0.9亿美元降至1.4亿美元", False, True),
])
def test_join_only_adds_operating_direction_when_the_comparison_is_missing(statement, already_delivered, conflict):
    handoff, draft = explanation_fixture(
        "Explain the change in annual net income.",
        "所得税由费用转为税项收益[E1]。" + statement + "[E1]。",
        metric="net_income",
    )
    evidence = [{
        "citation": "E1", "document_id": "ORBIT_FY2025", "fiscal_year": 2025,
        "ticker": "ORBIT", "period_end": "2025-12-31", "filed_at": "2026-01-30",
        "text": "Consolidated Statements of Operations\n| Year Ended\n| December 31, 2025 | December 31, 2024\n"
                "| (in millions of USD)\nOperating income | 140 | 90\nNet income | 100 | 70\n",
    }]
    findings, missing, _, audit = review_explanation(handoff, draft, evidence)
    assert missing == [] and (statement not in findings["why"]) is conflict
    assert ("合并经营利润较上一财年增加" not in findings["why"]) is already_delivered
    assert audit["deduplicated_operating_comparisons"] == (["why"] if already_delivered else [])
    assert audit["corrected_operating_directions"] == (["why"] if conflict else [])


@pytest.mark.parametrize("supervised", [False, True])
def test_opt_in_executor_binds_mixed_tasks_and_retains_a_source(supervised, filings, facts, monkeypatch):
    research = LocalResearch(Catalog(filings))
    executor = FinancialTurnExecutor(research, supervised=supervised)
    monkeypatch.setattr(executor, "read", lambda *_: facts)
    conversation = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    source = turn_for("AMD FY2025 合并营收是多少？")
    question = "AMD 和 MU FY2025 合并营收分别是多少，并解释管理层如何描述增长。"
    turn = turn_for(question, sequence=3)
    prepared = prepare_research_turn(conversation, turn, [], layered_baselines=True)
    resource = RunControl("run", RunPolicy(), provider_calls_enabled=False)
    trace = Trace(turn.id, {})
    result = executor(prepared, turn, trace, resource)
    assert result.outcome == "answered"
    assert all(amount in result.answer for amount in ("34,639", "37,378"))
    assert result.resolved_question == question and len(research.queries) == 1
    assert research.queries == [question]
    if supervised:
        assert [task.tickers for task in research.plan.tasks] == [["AMD"], ["MU"]]
        assert all("解释管理层" in need.source_quote for need in research.plan.needs)
        assert "产品组合改善[E1]" in result.answer and "制造成本降低[E2]" in result.answer
        assert not any(extra in result.answer for extra in ("346.39亿", "市场份额", "分部资料", "Fixed"))
        audit = trace.data["stages"][-1]["outputs"]["explanation_validation"]
        assert audit["discarded_data_value_sentences"] == 1
        assert audit["accepted"] == ["n1", "n2"] and not audit["missing"]
    else:
        assert research.plan is None and "Fixed filing explanation." in result.answer
    assert resource.provider_calls == 0
    assert trace.data["stages"][-1]["outputs"]["financial_amount"] == "complete"
    finished = source.model_copy(update={
        "status": "completed",
        "result": TurnResult(outcome="answered", prompt_id="decimal-v1", resolved_intent={
            "question": source.input.raw_message, "tickers": ["AMD"], "fact_years": [2025],
            "metric": "revenue", "business_scope": "consolidated",
        }),
    })
    recall = turn_for("回到 AMD FY2024，按之前的口径。", sequence=4)
    prepared = prepare_research_turn(conversation, recall, [], layered_baselines=True)
    binding = choose_dispatch(prepared, recall, research.store.catalog(), lambda *_: [finished])
    assert binding.history == (source.id,) and binding.task.targets[0].year == 2024
    assert choose_dispatch(
        prepared, recall, research.store.catalog(),
        lambda *_: [finished.model_copy(update={"conversation_id": "other"})],
    ) is None
    correction = turn_for("我说错了，应该看研发费用。", sequence=2)
    correction = correction.model_copy(update={"status": "completed"})
    assert choose_dispatch(
        prepared, recall, research.store.catalog(), lambda *_: [finished, correction],
    ) is None


def test_explanation_join_rejects_wrong_issuer_and_keeps_data(filings, facts, monkeypatch):
    research = LocalResearch(Catalog(filings), rejected_issuer="MU")
    executor = FinancialTurnExecutor(research, supervised=True)
    monkeypatch.setattr(executor, "read", lambda *_: facts)
    conversation = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    turn = turn_for("AMD 和 MU FY2025 合并营收分别是多少，并解释管理层如何描述增长。")
    trace = Trace(turn.id, {})
    result = executor(
        prepare_research_turn(conversation, turn, []), turn, trace,
        RunControl("run", RunPolicy(), provider_calls_enabled=False),
    )
    assert result.outcome == "partial_answer"
    assert all(amount in result.answer for amount in ("34,639", "37,378"))
    assert "产品组合改善[E1]" in result.answer and "制造成本降低" not in result.answer
    assert "管理层解释：MU" in result.answer
    assert trace.data["stages"][-1]["outputs"]["explanation_validation"]["missing"] == ["n2"]


@pytest.mark.parametrize("extra, complete", [("", False), ("，并量化各因素贡献", True)])
def test_explanation_handoff_keeps_open_requirements_on_regular_path(filings, facts, monkeypatch, extra, complete):
    research = LocalResearch(Catalog(filings))
    executor = FinancialTurnExecutor(research, supervised=True)
    monkeypatch.setattr(executor, "read", lambda *_: facts if complete else [f for f in facts if f.ticker == "AMD"])
    conversation = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    question = f"AMD 和 MU FY2025 合并营收分别是多少，并解释管理层如何描述增长{extra}。"
    turn = turn_for(question)
    trace = Trace(turn.id, {})
    executor(
        prepare_research_turn(conversation, turn, []), turn, trace,
        RunControl("run", RunPolicy(), provider_calls_enabled=False),
    )
    assert research.queries == [question] and research.plan is None
    assert not any(s["inputs"].get("handoff") for s in trace.data["stages"] if s["name"] == "financial_research")


INDEPENDENT = "AMD FY2025 合并营收是多少，另请总结年报披露的出口限制风险。"
DEPENDENT = "AMD FY2025 合并营收是多少，并解释年报披露的营收变化原因。"


class ScopedResearch(LocalResearch):
    def __init__(self, catalog, before_response):
        super().__init__(catalog)
        self.before_response = before_response

    def __call__(self, prepared, turn, trace, control):
        self.before_response()
        self.queries.append(prepared.request.question)
        self.plan = prepared.plan
        assert prepared.explanation_only
        trace.data["runtime_evidence"] = [{"citation": "E1", "document_id": "AMD_FY2025"}]
        trace.data["generation"] = {"structured_answer": {"sections": [
            {"need_id": "n1", "status": "supported", "answer": "公司披露出口许可可能限制销售[E1]。"}
        ]}}
        return TurnResult(outcome="answered", answer="公司披露出口许可可能限制销售[E1]。", route="retrieve_full")


def scheduled_run(filings, facts, *, parallel, question=INDEPENDENT, data=lambda: None,
                  research=lambda: None, cancelled=lambda: False, clock=None):
    worker = ScopedResearch(Catalog(filings), research)

    def read(*_):
        if control := current_control():
            control.before_sql()
        data()
        return facts

    executor = FinancialTurnExecutor(worker, supervised=True, parallel_reader=read if parallel else None)
    executor.read = read
    conversation = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    turn = turn_for(question)
    trace = Trace(turn.id, {})
    clock_args = {"clock": clock} if clock else {}
    control = RunControl("run", RunPolicy(), cancelled=cancelled, provider_calls_enabled=False, **clock_args)
    result = executor(prepare_research_turn(conversation, turn, []), turn, trace, control)
    assert control.provider_calls == 0
    return result, trace, control


def test_independent_worker_overlap_keeps_single_join_and_identical_result(filings, facts):
    from datetime import datetime
    from threading import Barrier

    barrier = Barrier(2, timeout=2)
    serial, _, _ = scheduled_run(filings, facts, parallel=False)
    expected = serial.model_dump()
    concurrent, trace, control = scheduled_run(
        filings, facts, parallel=True, data=barrier.wait, research=barrier.wait,
    )
    assert concurrent.model_dump() == expected and concurrent.outcome == "answered"
    rows = trace.data["stages"]
    stages = {row["name"]: row for row in rows}
    dispatch = stages["supervisor"]["outputs"]
    assert dispatch["schedule"] == "parallel" and dispatch["research_dependencies"] == []
    assert dispatch["schedule_reason"] == "filing_disclosure_scope_known_before_data"
    left, right = stages["financial_data"], stages["financial_research"]
    assert left["parent_id"] == right["parent_id"] and left["operation_id"] != right["operation_id"]
    timestamp = datetime.fromisoformat
    assert max(timestamp(v["started_at"]) for v in (left, right)) < min(
        timestamp(v["ended_at"]) for v in (left, right)
    )
    assert control.sql_attempts == 2  # Catalog and prepaid Data read.
    assert sum(row["name"] == "financial_join" for row in rows) == 1


def test_dependent_research_starts_after_data_validation(filings, facts):
    order = []
    _, trace, _ = scheduled_run(
        filings, facts, parallel=True, question=DEPENDENT,
        data=lambda: order.append("data"), research=lambda: order.append("research"),
    )
    assert order == ["data", "research"]
    stages = {stage["name"]: stage for stage in trace.data["stages"]}
    assert stages["supervisor"]["outputs"]["schedule"] == "serial"
    assert stages["supervisor"]["outputs"]["research_dependencies"] == ["verified_receipt"]
    assert stages["financial_review_data"]["ended_at"] <= stages["financial_research"]["started_at"]


@pytest.mark.parametrize("timed_out", ["data", "research", "both"])
def test_independent_branch_timeout_preserves_only_surviving_deliverables(filings, facts, timed_out):
    def timeout():
        raise TimeoutError("offline injected")

    result, trace, _ = scheduled_run(
        filings, facts, parallel=True,
        data=timeout if timed_out in {"data", "both"} else lambda: None,
        research=timeout if timed_out in {"research", "both"} else lambda: None,
    )
    assert result.outcome == ("deadline_exceeded" if timed_out == "both" else "partial_answer")
    assert ("34,639" in result.answer) == (timed_out == "research")
    assert ("公司披露出口许可" in result.answer) == (timed_out == "data")
    assert "超时" in result.answer
    stages = {stage["name"]: stage for stage in trace.data["stages"]}
    workers = stages["financial_join"]["outputs"]["workers"]
    assert (workers["data"] == "timeout") == (timed_out in {"data", "both"})
    assert (workers["research"] == "timeout") == (timed_out in {"research", "both"})


@pytest.mark.parametrize("code", ["request_cancelled", "request_deadline_exceeded"])
def test_global_stop_cannot_be_delivered_as_partial(filings, facts, code):
    from threading import Event

    stop = Event()
    options = {"cancelled": stop.is_set} if code == "request_cancelled" else {
        "clock": lambda: 181 if stop.is_set() else 0,
    }
    with pytest.raises(PolicyStop, match=code):
        scheduled_run(filings, facts, parallel=True, data=stop.set, **options)


@pytest.mark.parametrize("amount", ["经营现金为139,514百万美元", "Total cash was $139.514 billion.", "现金为1395.14亿元"])
def test_data_ownership_detects_equivalent_unit_renderings(amount):
    assert repeats_amount(amount, ((Decimal(139514000000), "USD"),))
    assert not repeats_amount(amount, ((Decimal(139514), "USD"),))


def test_router_leaves_ambiguous_pairs_and_unsupported_requirements_to_legacy(filings):
    catalog = Catalog(filings)
    session = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    for message in (
        "AMD FY2025 和 MU FY2024 合并营收分别是多少？",
        "AMD FY2025 合并营收，以及净利润是多少？",
        "AMD FY2025 合并营收是多少，预测明天股价。",
    ):
        turn = turn_for(message)
        assert choose_dispatch(prepare_research_turn(session, turn, []), turn, catalog) is None
    pending = PendingClarification(
        id="pending", originating_turn_id="turn-1", scope_revision=1,
        unresolved_fields=["scope"], question="请明确要比较的口径。",
    )
    session = session.model_copy(update={"revision": 1, "pending": pending})
    turn = turn_for("AMD FY2025 合并营收是多少？", sequence=2)
    turn.input.clarification_id = pending.id
    prepared = prepare_research_turn(session, turn, [])
    assert prepared.planning_context.pending_clarification == pending
    assert choose_dispatch(prepared, turn, catalog) is None


def test_supervisor_plans_natural_comparison_and_keeps_node_receipts(filings, facts, monkeypatch):
    research = LocalResearch(Catalog(filings, [{"ticker": "MU", "aliases": ["美光"]}]))
    executor = FinancialTurnExecutor(research, supervised=True)
    monkeypatch.setattr(executor, "read", lambda *_: facts)
    session = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=date(2026, 11, 18))
    turn = turn_for("美光 FY25 和 FY26 的期末库存是变多了吗？")
    prepared = prepare_research_turn(session, turn, [])
    trace = Trace(turn.id, {})
    control = RunControl("run", RunPolicy(), provider_calls_enabled=False)
    result = executor(prepared, turn, trace, control)
    assert result.outcome == "answered" and "2,017" in result.answer and not research.queries
    stages = {stage["name"]: stage for stage in trace.data["stages"]}
    assert list(stages) == [
        "financial_plan", "supervisor", "financial_data", "financial_review_data", "financial_join",
    ]
    assert stages["financial_plan"]["outputs"]["financial"]["operation"] == "difference"
    assert stages["supervisor"]["state_after"]["route"] == "data"
    assert stages["financial_data"]["state_after"]["receipt"]["verified_results"] == 1
    assert stages["financial_review_data"]["outputs"]["receipt_valid"]
    assert "8,355" in result.answer and "10,372" in result.answer and result.resolved_intent.unit == "USD millions"
    assert stages["financial_join"]["state_after"]["result"]["outcome"] == "answered"
    nodes = compile_supervisor().get_graph().nodes.keys()
    assert {"plan", "dispatch", "data", "research", "supervisor", "critic"} <= nodes
    assert "join" not in nodes
    assert not control.provider_calls


def test_supervisor_inherits_single_issuer_then_converts_verified_lookup(filings, facts, monkeypatch):
    research = LocalResearch(Catalog(filings))
    executor = FinancialTurnExecutor(research, supervised=True)
    monkeypatch.setattr(executor, "read", lambda *_: facts)
    session = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    anchor = turn_for("AMD FY2025 Embedded 收入多少？").model_copy(update={
        "status": "completed",
        "result": TurnResult(outcome="answered", answer="Verified segment answer", resolved_intent={
            "question": "AMD FY2025 Embedded 收入多少？", "tickers": ["AMD"], "business_scope": "Embedded",
        }),
    })
    second = turn_for("合并总收入先放一行。只给 FY25。", sequence=2)
    trace = Trace(second.id, {})
    result = executor(
        prepare_research_turn(session, second, [anchor]), second, trace,
        RunControl("run", RunPolicy(), provider_calls_enabled=False),
    )
    assert "34,639" in result.answer and result.resolved_intent.history_source_turn_ids == [anchor.id]
    assert result.resolved_intent.business_scope == "consolidated"
    committed = second.model_copy(update={"status": "completed", "result": result.model_copy(
        update={"disclosure_as_of": CUTOFF},
    )})
    third = turn_for("如果换成十亿美元？", sequence=3)
    converted = executor(
        prepare_research_turn(session, third, [committed, anchor]), third, Trace(third.id, {}),
        RunControl("run", RunPolicy(), provider_calls_enabled=False),
    )
    assert "34.639" in converted.answer and converted.resolved_intent.unit == "USD billions"
    assert converted.source_turn_ids == [second.id] and not research.queries


def test_supervisor_uses_legacy_evidence_if_natural_task_lacks_eligible_fact(filings, facts, monkeypatch):
    research = LocalResearch(Catalog(filings))
    executor = FinancialTurnExecutor(research, supervised=True)
    monkeypatch.setattr(executor, "read", lambda *_: [f for f in facts if f.fact_fy != 2023])
    session = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    turn = turn_for("MU 从 FY23 到 FY24 毛利多了多少？")
    trace = Trace(turn.id, {})
    result = executor(
        prepare_research_turn(session, turn, []), turn, trace,
        RunControl("run", RunPolicy(), provider_calls_enabled=False),
    )
    assert result.outcome == "answered" and result.answer == "Fixed filing explanation."
    assert trace.data["stages"][-1]["outputs"]["financial_amount"] == "research_fallback"


@pytest.mark.skipif(os.getenv("FINRAG_FINANCIAL_INTEGRATION") != "1", reason="requires published financial facts")
@pytest.mark.parametrize("workflow", ["tools", "supervisor"])
def test_conversation_endpoint_round_trip_is_provider_free(workflow, tmp_path, monkeypatch):
    change_request = "AMD FY2025 合并营收是多少，管理层如何解释变化？"

    class FixedSupervisorModel:
        def generate(self, messages, *, purpose, **kwargs):
            question = json.loads(messages[-1]["content"])["request"]["question"]
            assert purpose == "supervisor_planning" and question in {
                "AMD FY2025 合并营收是多少？", INDEPENDENT, change_request,
            }
            amount, _, disclosure = question.partition("，")
            objective = "Drivers of annual revenue change" if question == change_request else "Export control disclosure"
            proposal = {
                "intent": {"question": question, "tickers": ["AMD"], "fact_years": [2025],
                           "metric": "revenue", "business_scope": "consolidated"},
                "retained_result_ids": [],
                "research": {
                    "action": "retrieve", "as_of": CUTOFF.isoformat(), "period_basis": "report_fy",
                    "companies": [{"ticker": "AMD", "source_mention": "AMD", "report_years": [2025]}],
                    "needs": [
                        {"id": "n0", "description": "Consolidated revenue", "source_quote": amount},
                        {"id": "n1", "description": objective, "source_quote": disclosure},
                    ],
                    "tasks": [
                        {"id": "t0", "need_ids": ["n0"], "tickers": ["AMD"],
                         "dense_queries": ["AMD consolidated net revenue"], "keywords": ["net revenue"]},
                        {"id": "t1", "need_ids": ["n1"], "tickers": ["AMD"],
                         "dense_queries": [f"AMD {objective}"], "keywords": [objective]},
                    ],
                    "period_interpretation": "Explicit report year",
                    "temporal_scope": {"analysis_period": "FY2025", "source": "user_question",
                                       "source_quote": "FY2025", "rationale": "Explicit filing year"},
                },
                "data": {"need_ids": ["n0"], "research_depends_on_data": False,
                         "tool": {"metric": "revenue", "operation": "lookup",
                                  "targets": [{"ticker": "AMD", "year": 2025}]}},
                "execution": {"filings": [], "values_for": ["n0"], "refusal": None, "cutoff_quote": ""},
            }
            if not disclosure:
                proposal["research"]["needs"].pop()
                proposal["research"]["tasks"].pop()
            return {"answer": json.dumps(proposal), "finish_reason": "stop"}

    @contextmanager
    def no_provider(config, **kwargs):
        with resources(config, models=False) as (store, _, _, _):
            yield store, FixedSupervisorModel(), None, None

    monkeypatch.setattr("finrag.serving.conversation_api.resources", no_provider)
    monkeypatch.setattr("finrag.financial.workflow.ROOT", tmp_path)
    config = load_config(ROOT / "configs/conversation-memory-evaluation.json")
    dsn = settings().database_url.get_secret_value()
    repo = ConversationRepository(dsn, "finrag_conversations_t" + uuid4().hex)
    app = create_app(config, conversation_factory=live_factory(
        dsn, tmp_path, config, repo.schema, financial_workflow=workflow,
    ), conversation_live=True)
    try:
        repo.setup()
        with TestClient(app) as client:
            created = client.post("/conversations", json={"as_of": str(CUTOFF)}).json()
            path = f"/conversations/{created['id']}"
            payload = {"client_key": "test", "expected_revision": 0, "raw_message": "AMD FY2025 合并营收是多少？"}
            response = client.post(f"{path}/turns/stream", json=payload)
            assert response.status_code == 200 and "34,639" in response.text
            snapshot = client.get(path).json()
            result = snapshot["turns"][0]["result"]
            assert snapshot["conversation"]["revision"] == 1
            assert result["usage"]["provider_calls"] == 0
            assert ("supervisor" if workflow == "supervisor" else "financial_tool_route") in response.text
            if workflow == "supervisor":
                followup = {"client_key": "scale", "expected_revision": 1, "raw_message": "如果换成十亿美元？"}
                response = client.post(f"{path}/turns/stream", json=followup)
                assert response.status_code == 200 and "34.639" in response.text
                snapshot = client.get(path).json()
                result = snapshot["turns"][1]["result"]
                assert snapshot["conversation"]["revision"] == 2 and result["usage"]["provider_calls"] == 0
                assert result["resolved_intent"]["history_source_turn_ids"] == [snapshot["turns"][0]["id"]]
                assert "financial_plan" in response.text

                def fixed_disclosure(self, prepared, turn, trace, control):
                    assert prepared.supervisor_resolution is not None
                    prepared = replace(prepared, plan=prepared.supervisor_resolution.research)
                    return ScopedResearch(self.store.catalog(), lambda: None)(prepared, turn, trace, control)

                monkeypatch.setattr("finrag.agent.conversation.ExistingTurnExecutor.__call__", fixed_disclosure)
                response = client.post(f"{path}/turns/stream", json={
                    "client_key": "mixed", "expected_revision": 2, "raw_message": INDEPENDENT,
                })
                assert response.status_code == 200 and "filing_disclosure_scope_known_before_data" in response.text
                snapshot = client.get(path).json()
                assert snapshot["conversation"]["revision"] == 3
                result = snapshot["turns"][2]["result"]
                assert result["outcome"] == "answered" and result["usage"]["provider_calls"] == 0
                assert "34,639" in result["answer"] and "公司披露出口许可" in result["answer"]
                assert "accepted_data_assignment" in response.text
                assert "assigned_need" in response.text
                response = client.post(f"{path}/turns/stream", json={
                    "client_key": "change", "expected_revision": 3, "raw_message": change_request,
                })
                snapshot = client.get(path).json()
                result = snapshot["turns"][3]["result"]
                assert response.status_code == 200 and snapshot["conversation"]["revision"] == 4
                assert result["outcome"] == "answered" and result["usage"]["provider_calls"] == 0
                assert "34,639" in result["answer"] and "合并营收较 FY2024增加" in result["answer"]
                assert "annual_amount_comparison" in response.text
    finally:
        repo.connection.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(repo.schema)))
        repo.close()


@pytest.mark.parametrize("intent,metric,phrase,expected", [
    ("net_sales", "revenue", "FY24 合并净销售额", True),
    ("net-sales", "revenue", "total net sales for FY2024", True),
    ("net_sales", "net_income", "合并净销售额", False),
    ("net_sales", "revenue", "产品净销售额", False),
    ("net_sales", "revenue", "net sales in a segment", False),
    ("net_sales", "revenue", "total net sales of this product", False),
    ("net_sales", "revenue", "合并净利润", False),
])
def test_revenue_alias_requires_total_sales_in_the_delegated_quote(intent, metric, phrase, expected):
    assert binds_metric(intent, metric, phrase) is expected


@pytest.mark.parametrize("reference,years,previous,expected", [
    ("同一份年报", [2024], False, ("MU_FY2024",)),
    ("the same annual report", [2024], False, ("MU_FY2024",)),
    ("同一份年报", [2024, 2025], False, ()),
    ("上一份年报", [2024], False, ()),
    ("同一份年报", [2024], True, ()),
])
def test_first_turn_filing_reference_needs_an_unambiguous_antecedent(filings, reference, years, previous, expected):
    catalog = Catalog(filings)
    context = SimpleNamespace(latest_focus=object() if previous else None, latest_focus_turn_id="prior")
    request = Request(question=f"MU FY24 总收入多少？{reference}如何说明收入确认？", as_of=CUTOFF)
    plan = SimpleNamespace(period_basis="report_fy", companies=[
        CompanyScope(ticker="MU", source_mention="MU", report_years=years),
    ])
    assert filing_scope(request, context, catalog, plan, {"MU"}, []) == (expected, True)


@pytest.mark.parametrize("scenario", ["normal", "reversed", "lower", "tie", "wrong_citation", "missing"])
def test_peer_explanation_depends_on_validated_amounts(scenario, filings, facts, tmp_path, monkeypatch):
    import finrag.financial.workflow as flow
    from finrag.agent.policy import bind_control

    monkeypatch.setattr(flow, "ROOT", tmp_path)
    issuers = ["AMD", "MU"]
    amount = "AMD 和 MU FY2025 哪家合并营收更高"
    objective = "只解释较低的那家的收入变化" if scenario == "lower" else "只解释较高的那家的收入变化"
    question = f"{amount}？{objective}。"
    proposal = {
        "intent": {"question": question, "tickers": issuers, "fact_years": [2025],
                   "metric": "revenue", "business_scope": "consolidated"},
        "retained_result_ids": [],
        "research": {
            "action": "retrieve", "as_of": str(CUTOFF), "period_basis": "report_fy",
            "companies": [{"ticker": t, "source_mention": t, "report_years": [2025]} for t in issuers],
            "needs": [{"id": "compare", "description": "Compare revenue", "source_quote": amount},
                      {"id": "drivers", "description": "Describe drivers", "source_quote": objective}],
            "tasks": [
                {"id": key, "need_ids": [key], "tickers": issuers, "dense_queries": ["annual revenue"],
                 "keywords": ["net revenue"]} for key in ("compare", "drivers")
            ],
            "period_interpretation": "FY2025",
            "temporal_scope": {"analysis_period": "FY2025", "source": "user_question",
                               "source_quote": "FY2025", "rationale": "Explicit"},
        },
        "data": {"tool": {"operation": "lookup", "metric": "revenue", "targets": [
            {"ticker": t, "year": 2025} for t in (issuers[::-1] if scenario == "reversed" else issuers)
        ]}, "need_ids": ["compare"], "research_depends_on_data": False},
    }
    expected = "AMD" if scenario == "lower" else "MU"
    events = []

    def generate(messages, **kwargs):
        events.append(kwargs["purpose"])
        assert kwargs["purpose"] == "supervisor_planning"
        return {"answer": json.dumps(proposal), "finish_reason": "stop"}

    class Research:
        config = load_config(ROOT / "configs/conversation-memory-evaluation.json")
        store = SimpleNamespace(catalog=lambda: Catalog(filings))
        model = SimpleNamespace(generate=generate)

        def __call__(self, prepared, turn, trace, control):
            events.append("research")
            if scenario == "missing":
                assert not prepared.explanation_only
                return TurnResult(outcome="insufficient_evidence")
            assert prepared.explanation_only
            assert [c.ticker for c in prepared.plan.companies] == [expected]
            assert all(task.tickers == [expected] for task in prepared.plan.tasks)
            assert [need.id for need in prepared.plan.needs] == ["drivers"]
            assert prepared.request.as_of == CUTOFF and objective in prepared.request.question
            doc = "AMD" if scenario == "wrong_citation" else expected
            trace.data["runtime_evidence"] = [{"citation": "E1", "document_id": f"{doc}_FY2025"}]
            trace.data["generation"] = {"structured_answer": {"sections": [{
                "need_id": "drivers", "status": "supported", "answer": "管理层提到需求改善[E1]。",
            }]}}
            return TurnResult(outcome="answered", answer="管理层提到需求改善[E1]。")

    def read(*_):
        events.append("data")
        if scenario == "missing":
            return [f for f in facts if f.ticker != "AMD"]
        if scenario == "tie":
            return [f.model_copy(update={"value": Decimal(100)}) for f in facts]
        return facts

    executor = FinancialTurnExecutor(Research(), supervised=True)
    monkeypatch.setattr(executor, "read", read)
    turn = turn_for(question)
    conv = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    trace, control = Trace(turn.id, {}), RunControl("run", RunPolicy(), provider_calls_enabled=False)
    with bind_control(control):
        result = executor(prepare_research_turn(conv, turn, []), turn, trace, control)
    stages = {s["name"]: s["outputs"] for s in trace.data["stages"]}
    assert stages["supervisor"]["schedule"] == "serial" and control.provider_calls == 0
    review = stages["financial_review_data"]
    if scenario in {"missing", "tie", "wrong_citation"}:
        assert result.peer_order is None
    else:
        assert result.peer_order.higher.ticker == "MU" and result.peer_order.lower.ticker == "AMD"
        assert result.peer_order.explained_issuer == expected
    if scenario == "missing":
        assert review["research_fallback"] and review["selected_issuer"] is None
        assert result.outcome == "insufficient_evidence"
    elif scenario == "tie":
        assert review["peer_status"] == "tie" and "持平" in result.answer and "无法唯一选出" in result.answer
        assert events == ["supervisor_planning", "data"] and result.outcome == "partial_answer"
    else:
        assert events == ["supervisor_planning", "data", "research"]
        assert review["selected_issuer"] == expected
        assert set(result.resolved_intent.tickers) == set(issuers)
        assert result.outcome == ("partial_answer" if scenario == "wrong_citation" else "answered")
        assert ("需求改善" in result.answer) == (scenario != "wrong_citation")


# Independent arithmetic from the FY2025 10-K comparison columns, USD millions.
# The planner is a fixture. Dispatch, source selection, arithmetic, review and join are real.
@pytest.mark.parametrize(("metric", "operation", "issuers", "years", "objective", "reference", "unit"), [
    ("fcf", "yoy", ["AMD"], [2025, 2024],
     "按经营现金流减现金购建固定资产支出计算自由现金流同比增长率，并列出两年原值",
     100 * ((7709 - 974) / (3041 - 636) - 1), "%"),
    ("fcf", "average", ["MU"], [2025, 2024, 2023],
     "按经营现金流减现金购建固定资产支出计算自由现金流的算术平均值",
     ((17525 - 15857) + (8507 - 8386) + (1559 - 7676)) / 3, "USD"),
    ("net_margin", "percentage_point_change", ["AMD"], [2024, 2025],
     "净利率变动了多少个百分点", 100 * (4335 / 34639 - 1641 / 25785), "percentage_points"),
    ("net_margin", "percentage_point_change", ["AMD", "MU"], [2025],
     "两家净利率相差多少个百分点", 100 * (4335 / 34639 - 8539 / 37378), "percentage_points"),
    ("gross_margin", "average", ["MU"], [2023, 2024, 2025],
     "三年毛利率的算术平均值", 100 * (-1416 / 15540 + 5613 / 25111 + 14873 / 37378) / 3, "%"),
    ("net_margin", "average", ["AMD"], [2023, 2024, 2025],
     "三年净利率的算术平均值", 100 * (854 / 22680 + 1641 / 25785 + 4335 / 34639) / 3, "%"),
    ("operating_cash_flow", "average", ["MU"], [2024, 2025],
     "两年经营现金流的平均值", (8507 + 17525) / 2, "USD"),
    ("fcf", "difference", ["AMD", "MU"], [2025],
     "经营现金流减现金购建固定资产支出，计算两家自由现金流差额",
     (7709 - 974) - (17525 - 15857), "USD"),
])
def test_composed_annual_delivery(filings, facts, monkeypatch, tmp_path, metric, operation,
                                  issuers, years, objective, reference, unit):
    from finrag.agent.policy import bind_control
    from finrag.financial import workflow

    monkeypatch.setattr(workflow, "ROOT", tmp_path)
    question = " 和 ".join(issuers) + " 只用 FY2025 10-K，比较 " + "、".join(f"FY{y}" for y in years) + " " + objective + "？"
    targets = [{"ticker": t, "year": y} for t in issuers for y in years]
    proposal = {
        "intent": {"question": question, "tickers": issuers, "fact_years": years,
                   "metric": metric, "business_scope": "consolidated"},
        "retained_result_ids": [],
        "research": {
            "action": "retrieve", "as_of": str(CUTOFF), "period_basis": "report_fy", "period_interpretation": "explicit",
            "temporal_scope": {"analysis_period": str(years), "source": "user_question",
                               "source_quote": "FY2025 10-K", "rationale": "Pinned filing and comparison columns"},
            "companies": [{"ticker": t, "source_mention": t, "report_years": [2025]} for t in issuers],
            "needs": [{"id": "value", "description": objective, "source_quote": question}],
            "tasks": [{"id": "annual", "tickers": issuers, "need_ids": ["value"],
                       "dense_queries": ["annual consolidated statements"], "keywords": [metric]}],
        },
        "data": {"tool": {"operation": operation, "metric": metric, "targets": targets}, "need_ids": ["value"]},
    }

    def generate(messages, **kwargs):
        assert kwargs["purpose"] == "supervisor_planning"
        return {"answer": json.dumps(proposal), "finish_reason": "stop"}

    class NoResearch(SimpleNamespace):
        def __call__(self, prepared, turn, trace, control):
            plan = next(s for s in trace.data["stages"] if s["name"] == "financial_plan")
            pytest.fail(f"unexpected fallback {plan['outputs']['planning']}")

    research = NoResearch(
        store=SimpleNamespace(catalog=lambda: Catalog(filings)),
        config=load_config(ROOT / "configs/conversation-memory-evaluation.json"),
        model=SimpleNamespace(generate=generate),
    )
    executor = FinancialTurnExecutor(research, supervised=True)
    reads = []

    def read(task, cutoff, pins):
        reads.append((task.metrics, cutoff, pins))
        return facts  # Include distractors so that the executor has to check scope.

    executor.read = read
    session = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    turn = turn_for(question)
    trace, control = Trace(turn.id, {}), RunControl("run", RunPolicy(), provider_calls_enabled=False)
    with bind_control(control):
        result = executor(prepare_research_turn(session, turn, []), turn, trace, control)
    stages = {s["name"]: s for s in trace.data["stages"]}
    assert control.provider_calls == 0 and len(reads) == 1
    data = stages["financial_data"]
    assert data["inputs"]["calculation"]["reduction"] == operation
    assert data["inputs"]["deliveries"][0]["metric"] == metric
    row, = data["outputs"]["values"]
    assert row["unit"] == unit and row["reduction"] == operation
    assert len(row["inputs"]) == len(targets)
    value = Decimal(row["value"]) / (10**6 if unit == "USD" else 1)
    assert float(value) == pytest.approx(reference, rel=1e-12)
    assert stages["financial_join"]["outputs"]["data_deliveries"] == {"value": "complete"}
    assert result.outcome == "answered" and result.route == "financial_tools"
    assert set(result.report_document_ids) == {f"{t}_FY2025" for t in issuers}
    for operand in row["operands"]:
        assert operand["document_id"] in result.report_document_ids
        assert f"{operand['source_url']}#{operand['anchor']}" in result.answer
    if operation == "yoy":
        assert "6,735 百万" in result.answer and "2,405 百万" in result.answer
    if operation == "percentage_point_change" and len(issuers) > 1:
        assert "MU FY2025 比 AMD FY2025 高" in result.answer


@pytest.mark.parametrize("case", ["valid", "cutoff", "changed_document", "stale", "topic_switch", "different_owner",
                                  "partial", "wrong_metric", "tie", "foreign_subject"])
def test_verified_order_is_a_bounded_reference_only(filings, facts, case):
    from finrag.agent.conversation_layers import bound_recent_context
    from finrag.agent.state import ResolvedIntent
    from finrag.financial.workflow import verified_order, with_verified_order

    call = tool("difference", "gross_profit", ("MU", 2025), ("AMD", 2025))
    values = execute_tool(call, facts, CUTOFF)
    if case == "tie":
        values = values.model_copy(deep=True)
        a, b = values.values[0].operands
        a.value = b.value
        assert verified_order(values) is None
        return
    order = verified_order(values)
    assert {order.higher.ticker, order.lower.ticker} == {"AMD", "MU"}
    assert order.explained_issuer is None
    order.explained_issuer = "OTHER" if case == "foreign_subject" else order.lower.ticker
    session = Conversation(id="session", owner_id="owner", default_as_of=CUTOFF, created_at="now")
    previous = turn_for("Compare consolidated gross profit in FY25.")
    previous.status = "completed"
    previous.result = TurnResult(
        outcome="partial_answer" if case == "partial" else "answered", route="financial_tools",
        disclosure_as_of=CUTOFF, peer_order=order, answer="SECRET_ASSISTANT_PROSE",
        resolved_intent=ResolvedIntent(question=previous.input.raw_message, fact_years=[2025],
                                       tickers=["MU", "AMD"], metric="revenue" if case == "wrong_metric" else "gross_profit"),
        report_document_ids=[order.higher.document_id, order.lower.document_id],
    )
    current = turn_for("What did the larger one disclose about leases?", sequence=2)
    if case == "topic_switch":
        current.input.interaction = "topic_switch"
    work = SimpleNamespace(prepared=prepare_research_turn(session, current, [previous]), catalog=Catalog(filings),
                           turn=current)
    req = work.prepared.request
    if case == "cutoff":
        req = req.model_copy(update={"as_of": date(2023, 1, 1)})
    if case == "changed_document":
        order.higher.document_hash = "a" * 64
    if case == "stale":
        current.sequence += 1
    if case == "different_owner":
        previous.conversation_id = "other"
    ctx = with_verified_order(work, req, work.prepared.planning_context)
    payload = ctx.model_dump_json()
    assert "SECRET_ASSISTANT_PROSE" not in payload and "document_hash" not in payload
    if case == "valid":
        assert ctx.recent_users[-1].verified_order.explained_issuer == order.lower.ticker
        assert ctx.recent_users[-1].verified_order.higher == (order.higher.ticker, 2025)
        assert ctx.recent_users[-1].verified_order.lower == (order.lower.ticker, 2025)
        assert type(ctx).model_validate_json(payload) == ctx
        _, size = bound_recent_context(ctx)
        short, _ = bound_recent_context(ctx, budget=size - 1)
        assert not short.recent_users and "verified_order" not in short.model_dump_json()
    else:
        assert "verified_order" not in payload


@pytest.mark.parametrize("fault", ["none", "anchor", "amount", "omit", "extra"])
def test_join_only_delivers_verified_lookup_lines(filings, facts, monkeypatch, fault):
    call = tool("lookup", "revenue", ("AMD", 2024), ("AMD", 2023))
    docs = ("AMD_FY2024",)
    needs = [Need(id=f"y{year}", description="revenue", source_quote=f"FY{year} revenue") for year in (2024, 2023)]
    deliveries = financial_deliveries(call, needs, "source", docs, Catalog(filings), CUTOFF)
    dispatch = Dispatch(call, None, "test", report_ids=docs, deliveries=deliveries, strict_filing=True)
    turn = turn_for("AMD FY2024 and FY2023 revenue in the FY2024 report?")
    session = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    executor = FinancialTurnExecutor(SimpleNamespace(model=None), supervised=True)
    trace = Trace(turn.id, {})
    work = Work(executor, prepare_research_turn(session, turn, []), turn, trace,
                RunControl("run", RunPolicy(), provider_calls_enabled=False))
    receipt = execute_tool(call, facts, CUTOFF, docs)
    original = render_receipt(receipt, show_report=True)
    current, comparative = original.split("\n\n")
    changed = {
        "none": original,
        "anchor": original.replace(comparative, comparative.replace("#", "#changed-")),
        "amount": original.replace(comparative, comparative.replace("**", "**999", 1)),
        "omit": current,
        "extra": original + "\n\nUnrequested claim",
    }[fault]
    monkeypatch.setattr("finrag.financial.workflow.render_receipt", lambda *args, **kwargs: changed)
    answer = join(work, dispatch, receipt, None)
    intact = fault in {"none", "extra"}
    assert current in answer.answer and (comparative in answer.answer) == intact
    assert all(x not in answer.answer for x in ("#changed-", "**999", "Unrequested claim"))
    assert answer.outcome == ("answered" if intact else "partial_answer")
    check = trace.data["stages"][-1]["outputs"]
    assert check["display_filtered"] == (fault in {"amount", "anchor", "extra"})
    assert check["data_outputs"] == {"y2024": ["values"], "y2023": ["values"]}
    assert check["data_deliveries"] == {"y2024": "complete", "y2023": "complete" if intact else "partial"}


def test_confirmed_writer_gap_cannot_be_waived_by_supervisor(monkeypatch):
    import finrag.financial.workflow as flow

    question = "解释利润上涨的原因及其抵消因素。"
    answer = "客户订单增加[E1]。"
    handoff, draft = explanation_fixture(question, answer)
    draft["claim_bindings"] = [{"need_id": "why", "text": "客户订单增加", "sources": {"E1": ["orders rose"]}}]
    draft["structured_answer"]["sections"][0].update(status="partial", missing_evidence=["抵消因素"])
    turn = turn_for(question)
    c = Conversation(id="session", owner_id="owner", created_at="now", default_as_of=CUTOFF)
    work = Work(
        FinancialTurnExecutor(SimpleNamespace(model=None), supervised=True),
        prepare_research_turn(c, turn, []), turn, Trace(turn.id, {}),
        RunControl("run", RunPolicy(), provider_calls_enabled=False),
    )
    monkeypatch.setattr(flow, "review_coverage", lambda *_: pytest.fail("declared evidence gaps must survive"))
    result = join(
        work, Dispatch(tool("lookup", "gross_profit", ("ORBIT", 2025)), question, "fixture"),
        Receipt(values=[], missing=["unavailable fixture"]),
        TurnResult(outcome="partial_answer", answer=answer), handoff,
        proof=ResearchProof(draft, [{"citation": "E1", "document_id": "ORBIT_FY2025", "text": "orders rose"}]),
        model_review=True,
    )
    assert result.outcome == "partial_answer" and answer in result.answer
    assert "现有证据只能支持部分解释" in result.answer
