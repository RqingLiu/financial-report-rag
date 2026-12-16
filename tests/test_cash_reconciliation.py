from decimal import Decimal

import pytest

from finrag.agent.conversation_planning import ConversationPlanningContext
from finrag.agent.planner import Catalog
from finrag.core.models import Filing
from finrag.financial.cash_reconciliation import bind_comparison, reconciliation_rows

DEFINITION = (
    "Free cash flow is cash flow from operations reduced by “Purchases of property and equipment, "
    "net of proceeds from sales and incentives.” The following is a reconciliation (in millions)."
)
TABLE = """| Years Ended July 31,
 | 2024 | | 2025
Net cash provided by operating activities | $ | 70 | | $ | 120
Purchases of property and equipment, net of proceeds from sales and incentives | (25) | | (65)
Free cash flow | $ | 45 | | $ | 55
"""


@pytest.mark.parametrize(("definition", "table", "period", "expected"), [
    (DEFINITION, TABLE, "2025-07-31", (Decimal(55), Decimal(120), Decimal(65), "millions", "")),
    (DEFINITION, TABLE, "2025-12-31", None),
    (DEFINITION, TABLE.replace("$ | 55", "$ | 52"), "2025-07-31", None),
    (DEFINITION, TABLE.replace("(65)", "65"), "2025-07-31", None),
    (DEFINITION, TABLE.replace("$ | 55", "55").replace("$ | 45", "45"), "2025-07-31", None),
    (DEFINITION, TABLE.replace("Net cash provided", "(in billions)\nNet cash provided"), "2025-07-31", None),
    (DEFINITION.replace("sales and incentives", "sales"), TABLE, "2025-07-31", None),
    (DEFINITION.replace("(in millions)", ""), TABLE, "2025-07-31", None),
])
def test_reported_reconciliation_needs_same_fiscal_column_unit_and_explicit_formula(definition, table, period, expected):
    assert reconciliation_rows(table, definition, period) == expected


@pytest.mark.parametrize(("question", "prior_formula", "cutoff", "accepted"), [
    ("他们自行披露的 FY25 自由现金流是多少？为何与上轮代理值不同？", "gross cash capex", "2026-02-25", True),
    ("What was its reported FCF in FY25? Why does it differ from our prior proxy?", "gross cash capex", "2026-02-25", True),
    ("他们自行披露的 FY25 自由现金流是多少？为何与上轮代理值不同？", "gross cash capex", "2025-08-10", False),
    ("POLAR 自行披露的 FY25 自由现金流是多少？为何与上轮代理值不同？", "gross cash capex", "2026-02-25", False),
    ("他们自行披露的 FY25 自由现金流是多少？为何与上轮代理值不同？原因也解释一下。", "gross cash capex", "2026-02-25", False),
    ("他们自行披露的 FY25 自由现金流是多少？为何与上轮代理值不同？", "net capex", "2026-02-25", False),
    ("他们自行披露的 FY25 自由现金流是多少？为何与上轮代理值不同？", "gross cash capex net of proceeds", "2026-02-25", False),
])
def test_reconciliation_scope_is_anchored_to_user_formula_and_eligible_issuer(question, prior_formula, cutoff, accepted):
    filing = Filing(
        id="orbit-25", ticker="ORBIT", cik=1234, fiscal_year=2025, form="10-K", accession="123-45",
        period_end="2025-07-31", filed_at="2025-08-28", source_url="https://www.sec.gov/example",
    )
    catalog = Catalog([filing, filing.model_copy(update={"id": "polar-25", "ticker": "POLAR", "cik": 6789})])
    origin = f"Calculate ORBIT FY25 using operating cash flow less {prior_formula}."
    context = ConversationPlanningContext(
        latest_focus={
            "question": origin, "tickers": ["ORBIT"], "fact_years": [2025], "metric": "fcf",
            "formula": "fcf", "business_scope": "consolidated",
        },
        latest_focus_turn_id="user-1", recent_users=[{"question": origin, "turn_id": "user-1"}],
        prior_report_ids=["orbit-25"], comparison_status="inactive",
    )
    plan = {"as_of": cutoff, "companies": [{"ticker": "ORBIT", "report_years": [2025]}], "excluded_tickers": []}
    bound = bind_comparison(question, context, catalog, plan)
    assert bound == ((filing, "user-1") if accepted else None)
