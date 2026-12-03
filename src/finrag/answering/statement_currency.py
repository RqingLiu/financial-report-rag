"""Verify a statement's printed currency against its original Inline XBRL fact."""

import re
from datetime import date
from decimal import InvalidOperation

from lxml import etree, html

from finrag.agent.policy import check_control
from finrag.answering.calculations import numeric
from finrag.core.config import ROOT
from finrag.core.files import digest
from finrag.ingestion.parse import strip_hidden, table_data, text_content

ASSET_ROOT = ROOT / "data/raw"
MAX_RAW_BYTES = 25_000_000
INSTANCE = "http://www.xbrl.org/2003/instance"
INLINE = "http://www.xbrl.org/2013/inlineXBRL"
ISO4217 = "http://www.xbrl.org/2003/iso4217"
SCALE = {"千": "3", "百万": "6", "十亿": "9"}


def qualified(element, token):
    prefix, separator, local = token.partition(":")
    if not separator:
        return None, token
    for ancestor in (element, *element.iterancestors()):
        if uri := ancestor.get(f"xmlns:{prefix}"):
            return uri, local
    return None, local


def instances(root, local):
    return [
        node for node in root.iter()
        if isinstance(node.tag, str) and node.tag.endswith(f":{local}")
        and qualified(node, node.tag) == (INSTANCE, local)
    ]


def annual_context(context, filing):
    fields = {}
    for name in ("identifier", "startdate", "enddate"):
        values = instances(context, name)
        if len(values) != 1:
            return False
        fields[name] = (values[0].text or "").strip()
    if (
        fields["identifier"].lstrip("0") != str(filing.cik)
        or fields["enddate"] != filing.period_end
        or any(isinstance(node.tag, str) and node.tag.split(":")[-1] in {
            "explicitmember", "typedmember", "segment", "scenario",
        } for node in context.iter())
    ):
        return False
    try:
        return 350 <= (date.fromisoformat(fields["enddate"]) - date.fromisoformat(fields["startdate"])).days <= 380
    except ValueError:
        return False


def prove_statement_currency(filing, table, labels, scale, value, *, archive=ASSET_ROOT):
    """Return the matching unit with provenance; absence leaves the printed unit intact."""
    if not filing.sha256 or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", filing.id):
        return None
    check_control()
    try:
        source = (archive / f"{filing.id}.html").resolve()
        if not source.is_relative_to(archive.resolve()):
            return None
        with source.open("rb") as stream:
            raw = stream.read(MAX_RAW_BYTES + 1)
        if len(raw) > MAX_RAW_BYTES or digest(raw) != filing.sha256:
            return None
        root = html.fromstring(raw, parser=html.HTMLParser(no_network=True))
        contexts = instances(root, "context")
        units = instances(root, "unit")
        # Namespace declarations survive removal of the hidden content; resolve units first.
        currencies = {}
        for unit in units:
            measures = instances(unit, "measure")
            if len(unit) == len(measures) == 1 and unit.get("id"):
                uri, symbol = qualified(measures[0], (measures[0].text or "").strip())
                if uri == ISO4217 and re.fullmatch("[A-Z]{3}", symbol):
                    currencies[unit.get("id")] = symbol
        if len({u.get("id") for u in units}) != len(units) or len({
            c.get("id") for c in contexts
        }) != len(contexts):
            return None
        allowed_contexts = {c.get("id") for c in contexts if c.get("id") and annual_context(c, filing)}

        strip_hidden(root)
        path = table.locator.get("xpath")
        if not isinstance(path, str) or not path.startswith("/html/"):
            return None
        nodes = root.xpath(path)
    except (OSError, etree.Error, ValueError):
        return None
    if len(nodes) != 1 or getattr(nodes[0], "tag", None) != "table":
        return None
    element = nodes[0]
    rows = table_data(element)["source_rows"]
    if "\n".join(" | ".join(row) for row in rows).strip() != table.text:
        return None

    findings = []
    for row in element.iter("tr"):
        if next(row.iterancestors("table"), None) is not element:
            continue
        column = next((n for n in row if n.tag in {"td", "th"}), None)
        if column is None or text_content(column).casefold() not in labels:
            continue
        for fact in row.iter():
            if not isinstance(fact.tag, str) or qualified(fact, fact.tag) != (INLINE, "nonfraction"):
                continue
            unit, context = fact.get("unitref"), fact.get("contextref")
            if context not in allowed_contexts:
                continue
            if unit not in currencies or fact.get("scale") != SCALE[scale]:
                return None
            try:
                observed = numeric(text_content(fact))
            except (ValueError, InvalidOperation):
                return None
            if fact.get("sign") == "-":
                observed = -abs(observed)
            if observed != value:
                return None
            findings.append({
                "currency": currencies[unit], "unit_ref": unit, "context_ref": context,
                "table_block_id": table.id, "filing_sha256": filing.sha256,
                "scale": fact.get("scale"), "source": "hash_verified_inline_xbrl",
            })
    check_control()
    return findings[0] if len(findings) == 1 else None
