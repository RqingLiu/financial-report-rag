from decimal import Decimal

import pytest
from lxml import html

from finrag.answering.statement_currency import prove_statement_currency
from finrag.core.files import digest
from finrag.core.models import Block, Filing
from finrag.ingestion.parse import strip_hidden, table_data

DOCUMENT = """
<html xmlns:xbrli="http://www.xbrl.org/2003/instance"
      xmlns:money="http://www.xbrl.org/2003/iso4217"
      xmlns:ix="http://www.xbrl.org/2013/inlineXBRL">
  <body><ix:header>
    <xbrli:context id="current">
      <xbrli:entity><xbrli:identifier>000123</xbrli:identifier></xbrli:entity>
      <xbrli:period><xbrli:startDate>2024-01-01</xbrli:startDate>
        <xbrli:endDate>2024-12-31</xbrli:endDate></xbrli:period>
    </xbrli:context>
    <xbrli:unit id="usd"><xbrli:measure>money:CAD</xbrli:measure></xbrli:unit>
  </ix:header>
    <table><tr><td>Net revenue</td><td>$</td><td>
      <ix:nonFraction unitRef="usd" contextRef="current" scale="6">15</ix:nonFraction>
    </td></tr></table>
  </body>
</html>
"""


@pytest.mark.parametrize(("fault", "expected"), [
    (None, "CAD"), ("unmatched_hash", None), ("unmatched_table", None),
    ("wrong_namespace", None), ("wrong_period", None), ("wrong_scale", None),
    ("wrong_amount", None), ("duplicated_context", None),
])
def test_prove_currency_from_exact_filing_context_and_unit(tmp_path, fault, expected):
    document = DOCUMENT
    if fault == "duplicated_context":
        document = document.replace(
            "</xbrli:context>", '</xbrli:context><xbrli:context id="current"></xbrli:context>',
        )
    replacements = {
        "wrong_namespace": ("http://www.xbrl.org/2003/iso4217", "https://example.invalid/fake"),
        "wrong_period": ("2024-12-31", "2024-09-30"),
        "wrong_scale": ('scale="6"', 'scale="3"'),
    }
    if fault in replacements:
        document = document.replace(*replacements[fault])
    raw = document.encode()
    (tmp_path / "filing.html").write_bytes(raw)
    filing = Filing(
        id="filing", ticker="ACME", cik=123, fiscal_year=2024, form="10-K", accession="test",
        period_end="2024-12-31", filed_at="2025-02-01", source_url="https://example.invalid",
        sha256=digest(b"another filing" if fault == "unmatched_hash" else raw),
    )
    root = html.fromstring(raw)
    strip_hidden(root)
    element = root.xpath("//table")[0]
    text = "\n".join(" | ".join(row) for row in table_data(element)["source_rows"])
    table = Block(
        id="income-statement", document_id=filing.id, ordinal=1, kind="table", section="Item 8",
        text=text + " altered" if fault == "unmatched_table" else text, start=0, end=len(text),
        locator={"xpath": root.getroottree().getpath(element)},
    )
    value = Decimal(14 if fault == "wrong_amount" else 15)
    proof = prove_statement_currency(filing, table, ("net revenue",), "百万", value, archive=tmp_path)
    assert (proof["currency"] if proof else None) == expected
    if proof:
        assert proof["unit_ref"] == "usd"
        assert proof["context_ref"] == "current"
