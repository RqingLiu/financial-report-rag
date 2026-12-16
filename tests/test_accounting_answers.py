from copy import deepcopy
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from finrag.agent.planner import Catalog
from finrag.core.models import Filing
from finrag.financial.accounting_answers import inventory_totals_match, verified_accounting_answer

OPERATING_CASH = """Consolidated Statements of Cash Flows
(in millions of USD)
Year Ended December 31, | 2024 | 2025
Operating activities
Net income | 90 | 100
Adjustments:
Depreciation | 25 | 31
Share-based compensation | 2 | 6
Changes in assets and liabilities:
Accounts receivable | (6) | (10)
Deferred revenue | 2 | 4
Net cash provided by operating activities | 113 | 131
Investing activities
"""

NET_PROFIT = """Consolidated Statement of Operations
(in millions of USD)
For the year ended | December 31, 2025 | December 31, 2024
Revenue | 300 | 200
Net income (loss) | 70 | (40)
"""

INVENTORY_NOTE = """As of | December 31, 2025 | December 31, 2024
Raw materials | $ | 60 | $ | 25
Work in progress | 75 | 65
Finished goods | 15 | 20
Total inventories | $ | 150 | $ | 110
Note 4. Inventories
(All tabular amounts in millions)
"""


def inputs(question, table, *, metric="net_income", years=(2024, 2025), formula="yoy", quote=None):
    filing = Filing(id="orbt-2025-k", ticker="ORBT", cik=1, fiscal_year=2025, form="10-K",
                    accession="2025-file", period_end="2025-12-31", filed_at="2026-02-18",
                    source_url="https://example.com/filing")
    catalog = Catalog([filing], [{"ticker": "ORBT", "name": "Orbit", "aliases": []}])
    return catalog, {
        "inputs": {"original_question": question, "confirmed_context": {"report_document_id": filing.id}},
        "plan": {"as_of": "2026-12-11", "companies": [{"ticker": "ORBT", "report_years": [2025]}],
                 "needs": [{"id": "n1", "source_quote": quote or question}]},
        "conversation_resolution": {"intent": {"business_scope": "consolidated", "tickers": ["ORBT"],
                                               "fact_years": list(years), "metric": metric, "formula": formula,
                                               "history_source_turn_ids": ["prior"]}},
        "runtime_evidence": [{"citation": "E7", "document_id": filing.id, "text": table}],
    }


@pytest.mark.parametrize(("base", "expected"), [("(40)", "+110"), ("0", "+70"), ("40", None)])
def test_growth_boundary_uses_actual_signed_fiscal_base(base, expected):
    q = "Tell me about the standard net income year-over-year growth rate. Is the rate comparable if the base year was negative?"
    catalog, data = inputs(q, NET_PROFIT.replace("(40)", base))
    result = verified_accounting_answer(data, catalog)
    if expected is None:
        assert result is None
    else:
        assert expected in result["answer"] and "%" not in result["answer"]
        assert result["accounting_check"]["citation"] == "E7" and result["model_called"] is False
    data["plan"]["as_of"] = "2026-02-17"
    assert verified_accounting_answer(data, catalog) is None


def test_cash_bridge_requires_complete_reconciliation_and_requested_scope():
    q = "Orbit 经营现金流和净利润是两个不同的指标吗？两者为何不同？不需要计算自由现金流。"
    catalog, data = inputs(q, OPERATING_CASH, years=(2025,))
    result = verified_accounting_answer(data, catalog)
    assert result["accounting_check"]["decision"] == "operating_cash_bridge"
    assert "**131**" in result["answer"] and "**+31**" in result["answer"]
    faults = (
        OPERATING_CASH.replace("Depreciation | 25 | 31\n", ""),
        OPERATING_CASH.replace(" | 131", " | 132"),
        OPERATING_CASH.replace("Year Ended December 31,", "Three Months Ended December 31,"),
    )
    for table in faults:
        altered = deepcopy(data)
        altered["runtime_evidence"][0]["text"] = table
        assert verified_accounting_answer(altered, catalog) is None
    data["inputs"]["original_question"] += "再解释管理层对这项变化的归因。"
    assert verified_accounting_answer(data, catalog) is None


def test_inventory_requires_clear_component_scope_and_matching_data_totals():
    quote = "按库存明细，增加主要来自原材料、在制品还是成品"
    question = f"Orbit FY25 存货变了多少？{quote}？"
    catalog, data = inputs(question, INVENTORY_NOTE, metric="inventory", quote=quote)
    assert verified_accounting_answer(data, catalog) is None
    result = verified_accounting_answer(data, catalog, explanation_only=True)
    assert "**原材料**" in result["answer"] and "在制品 +10" in result["answer"] and "成品 -5" in result["answer"]
    proof = result["accounting_check"]
    fact = {"metric": "inventory", "ticker": "ORBT", "currency": "USD"}
    current, prior = [SimpleNamespace(**fact, fact_fy=year, value=Decimal(value), end=end, document_id=doc)
                      for year, value, end, doc in [
                          (2025, "150000000", date(2025, 12, 31), "orbt-2025-k"),
                          (2024, "110000000", date(2024, 12, 31), "orbt-2024-k"),
                      ]]
    receipt = SimpleNamespace(values=[SimpleNamespace(operands=[current, prior])])
    assert inventory_totals_match(proof, receipt, data["runtime_evidence"])
    current.value += 1
    assert not inventory_totals_match(proof, receipt, data["runtime_evidence"])
    data["runtime_evidence"][0]["text"] = INVENTORY_NOTE.replace("150", "140")
    assert verified_accounting_answer(data, catalog, explanation_only=True) is None
