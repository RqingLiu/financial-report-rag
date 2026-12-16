"""Typed consolidated financial facts and verified Inline XBRL extraction."""

import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Literal

from lxml import html
from pydantic import model_validator

from finrag.agent.planner import Contract
from finrag.answering.calculations import numeric
from finrag.answering.statement_currency import INLINE, ISO4217, instances, qualified
from finrag.core.files import digest
from finrag.ingestion.parse import text_content

Metric = Literal["revenue", "gross_profit", "net_income", "operating_cash_flow", "cash_ppe", "inventory"]
CONCEPTS = {
    "Revenues": "revenue",
    "SalesRevenueNet": "revenue",
    "RevenueFromContractWithCustomerExcludingAssessedTax": "revenue",
    "GrossProfit": "gross_profit",
    "NetIncomeLoss": "net_income",
    "NetCashProvidedByUsedInOperatingActivities": "operating_cash_flow",
    "PaymentsToAcquirePropertyPlantAndEquipment": "cash_ppe",
    "InventoryNet": "inventory",
}
US_GAAP = re.compile(r"https?://fasb.org/us-gaap/\d{4}(?:-\d{2}-\d{2})?")
PRODUCTIVE_ASSETS = "PaymentsToAcquireProductiveAssets"
PPE_PURCHASE_ROW = re.compile(
    r"(?:purchases of|payments to acquire) property(?:,? plant,?)? and equipment", re.IGNORECASE,
)
CASH_FLOW_OPERATING_ROW = re.compile(
    r"net cash (?:provided by(?: \(used in\))?|used in|from) operating activities", re.IGNORECASE,
)


def investing_ppe_purchase(node):
    """Confirm the broader tag is the gross PP&E line of a cash-flow statement."""
    row = next(node.iterancestors("tr"), None)
    table = next(node.iterancestors("table"), None)
    if row is None or table is None:
        return False
    section, operating_total = None, False
    for table_row in table.iter("tr"):
        if next(table_row.iterancestors("table"), None) is not table:
            continue
        label = next((text for cell in table_row if cell.tag in {"td", "th"} and (text := text_content(cell))), "")
        if table_row is row:
            return bool(operating_total and section == "investing" and PPE_PURCHASE_ROW.fullmatch(label))
        title = label.rstrip(":").casefold()
        if title in {"investing activities", "cash flows from investing activities"}:
            section = "investing"
        elif title in {"financing activities", "cash flows from financing activities"}:
            section = "financing"
        operating_total |= bool(CASH_FLOW_OPERATING_ROW.fullmatch(label))
    return False


class Fact(Contract):
    ticker: str
    metric: Metric
    fact_fy: int
    report_fy: int
    start: date | None
    end: date
    filed: date
    document_id: str
    accession: str
    document_hash: str
    source_url: str
    form: Literal["10-K", "10-K/A"]
    amends_document_id: str | None
    concept: str
    taxonomy: str
    context: str
    anchor: str
    currency: str
    displayed: str
    scale: int
    value: Decimal
    basis: Literal["original_annual", "comparative_annual", "amended_annual"]

    @model_validator(mode="after")
    def match_context(self):
        if (self.start is None) != (self.metric == "inventory"):
            raise ValueError("wrong_period_kind")
        if self.start and not 350 <= (self.end - self.start).days <= 380:
            raise ValueError("nonannual_financial_fact")
        if self.end > self.filed or self.fact_fy > self.report_fy:
            raise ValueError("invalid_filing_period")
        return self


def contexts_for(root, filing, fiscal_ends, numeric_nodes):
    contexts = {}
    for node in instances(root, "context"):
        ident = node.get("id")
        if not ident or ident in contexts:
            continue
        contexts[ident] = None
        identifiers = instances(node, "identifier")
        if len(identifiers) != 1 or (identifiers[0].text or "").strip().lstrip("0") != str(filing.cik):
            continue
        if any(isinstance(n.tag, str) and n.tag.split(":")[-1] in {
            "segment", "scenario", "explicitmember", "typedmember",
        } for n in node.iter()):
            continue
        start, end, instant = (instances(node, key) for key in ("startdate", "enddate", "instant"))
        try:
            if len(instant) == 1 and not start and not end:
                first, last = None, date.fromisoformat((instant[0].text or "").strip())
            elif len(start) == len(end) == 1 and not instant:
                first, last = (date.fromisoformat((d[0].text or "").strip()) for d in (start, end))
                if not 350 <= (last - first).days <= 380:
                    continue
            else:
                continue
        except ValueError:
            continue
        contexts[ident] = first, last
    fiscal_ends = comparative_fiscal_ends(numeric_nodes, contexts, fiscal_ends, filing)
    return {
        identifier: (fiscal_ends[period[1]], *period)
        for identifier, period in contexts.items()
        if period and period[1] in fiscal_ends and fiscal_ends[period[1]] <= filing.fiscal_year
    }


def comparative_fiscal_ends(numeric_nodes, contexts, fiscal_ends, filing):
    """Bind consecutive comparative annual contexts to the known current year-end."""
    concepts_by_period = defaultdict(set)
    for node in numeric_nodes:
        context = contexts.get(node.get("contextref"))
        taxonomy, concept = qualified(node, node.get("name", ""))
        if (
            context and context[0] and CONCEPTS.get(concept) in {"revenue", "gross_profit", "net_income"}
            and taxonomy and US_GAAP.fullmatch(taxonomy)
            and qualified(node, node.tag)[0] == INLINE and node.get("xsi:nil") not in {"true", "1"}
        ):
            concepts_by_period[context].add(concept)
    annual_by_end = defaultdict(list)
    for period in concepts_by_period:
        annual_by_end[period[1]].append(period)
    verified = dict(fiscal_ends)
    by_year = {year: end for end, year in verified.items()}
    end, year = date.fromisoformat(filing.period_end), filing.fiscal_year
    while len(annual_by_end[end]) == 1:
        current, = annual_by_end[end]
        previous_end = current[0] - timedelta(days=1)
        year -= 1
        if (
            len(annual_by_end[previous_end]) != 1
            or verified.get(previous_end, year) != year
            or by_year.get(year, previous_end) != previous_end
        ):
            break
        previous, = annual_by_end[previous_end]
        if not concepts_by_period[current] & concepts_by_period[previous]:
            break
        verified[previous_end] = year
        by_year[year] = previous_end
        end = previous_end
    return verified


def extract_facts(raw, filing, issuer_filings, *, allow_productive_assets=False):
    """Extract registered and consecutively dated consolidated annual facts."""
    if not filing.sha256 or digest(raw) != filing.sha256 or filing.form not in {"10-K", "10-K/A"}:
        raise ValueError("financial_source_identity_mismatch")
    root = html.fromstring(raw, parser=html.HTMLParser(no_network=True))
    fiscal_ends = {}
    for other in issuer_filings:
        if other.cik == filing.cik:
            end = date.fromisoformat(other.period_end)
            if end in fiscal_ends and fiscal_ends[end] != other.fiscal_year:
                raise ValueError("conflicting_fiscal_calendar")
            fiscal_ends[end] = other.fiscal_year
    numeric_nodes = [
        node for node in root.iter() if isinstance(node.tag, str) and node.tag.endswith(":nonfraction")
    ]
    contexts = contexts_for(root, filing, fiscal_ends, numeric_nodes)
    currencies = {}
    for unit in instances(root, "unit"):
        measures = instances(unit, "measure")
        if len(unit) == len(measures) == 1:
            uri, symbol = qualified(measures[0], (measures[0].text or "").strip())
            if uri == ISO4217 and re.fullmatch("[A-Z]{3}", symbol):
                currencies[unit.get("id")] = symbol
    dates = instances(root, "context")
    units = instances(root, "unit")
    if any(len(nodes) != len({node.get("id") for node in nodes}) for nodes in (dates, units)):
        raise ValueError("duplicate_xbrl_context_or_unit")
    facts = []
    for node in numeric_nodes:
        taxonomy, concept = qualified(node, node.get("name", ""))
        metric = CONCEPTS.get(concept)
        if allow_productive_assets and concept == PRODUCTIVE_ASSETS and investing_ppe_purchase(node):
            metric = "cash_ppe"
        context_id = node.get("contextref")
        period = contexts.get(context_id)
        currency = currencies.get(node.get("unitref"))
        anchor = node.get("id", "")
        anchor_ok = re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", anchor)
        if (
            qualified(node, node.tag) != (INLINE, "nonfraction")
            or not (metric and taxonomy and US_GAAP.fullmatch(taxonomy))
            or not (period and currency and anchor_ok)
            or (period[1] is None) != (metric == "inventory")
            or node.get("xsi:nil") in {"true", "1"}
        ):
            continue
        if node.get("format", "").partition(":")[2] not in {"", "num-dot-decimal", "numdotdecimal", "fixed-zero"}:
            continue
        if node.get("sign") not in {None, "-"} or not re.fullmatch(r"[0-9]", node.get("scale", "0")):
            continue
        shown = text_content(node)
        try:
            value = Decimal(0) if node.get("format", "").endswith(":fixed-zero") else numeric(shown)
        except (ValueError, InvalidOperation):
            continue
        if node.get("sign") == "-":
            value = -abs(value)
        scale = int(node.get("scale", "0"))
        fy, start, end = period
        facts.append(Fact(
            ticker=filing.ticker, metric=metric, fact_fy=fy, report_fy=filing.fiscal_year,
            start=start, end=end, filed=date.fromisoformat(filing.filed_at), document_id=filing.id,
            accession=filing.accession, document_hash=filing.sha256, source_url=filing.source_url,
            form=filing.form, amends_document_id=filing.amends_document_id, concept=concept,
            taxonomy=taxonomy, context=context_id, anchor=anchor, currency=currency, displayed=shown,
            scale=scale, value=value.scaleb(scale),
            basis="amended_annual" if filing.form == "10-K/A"
            else "comparative_annual" if fy != filing.fiscal_year else "original_annual",
        ))
    return facts
