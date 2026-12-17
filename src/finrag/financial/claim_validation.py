"""Conservative evidence-only transformations over an already checked filing."""
import re
from decimal import Decimal, InvalidOperation

from finrag.agent.scope import explicit_fiscal_years
from finrag.answering.claims import render_claim
from finrag.financial.explanation import (
    NUMBER,
    SOURCE_SENTENCES,
    quantified_attribution,
    verified_attribution,
)


def covered_comparison(binding, body):
    """Recognize only whole comparisons of two verified annual rates.

    A number match alone cannot distinguish a driver, exclusion or offset.
    Reject unknown wording rather than stripping anything from a sentence.
    """
    rows = list(body["data"].values())
    if len(rows) != 2 or any(r["reduction"] or r["unit"] != "%" for r in rows):
        return False
    left, right = rows
    if left["metric"] != right["metric"] or left["name"] != right["name"]:
        return False
    issuer, = body["scope"]
    ticker = issuer["ticker"]
    rates = {}
    for row in rows:
        targets = {(f["ticker"], f["fact_fy"]) for f in row["operands"]}
        if len(targets) != 1:
            return False
        owner, year = targets.pop()
        if owner != ticker:
            return False
        rates[year] = Decimal(row["value"])
    if len(rates) != 2 or body["selected_year"] not in rates:
        return False

    # This is a closed display grammar. An extra word, including a qualifier,
    # makes the entire statement ineligible for automatic suppression.
    labels = (left["name"], left["metric"].replace("_", ""))
    label = "(?:" + "|".join(map(re.escape, labels)) + ")"

    def pair(key):
        return (rf"(?:FY(?P<fy{key}>\d{{4}})|(?P<year{key}>\d{{4}})财年)"
                rf"(?:的?(?P<label{key}>{label})(?:为|是|was|is)?|的)?(?P<rate{key}>[+-]?\d+(?:\.\d+)?)%")

    text = "".join(binding["text"].split())
    match = re.fullmatch(
        rf"{re.escape(ticker)}{pair(1)}[，,]?(?P<relation>高于|低于|above|below){pair(2)}",
        text, re.IGNORECASE,
    )
    if not match or not (match["label1"] or match["label2"]):
        return False
    y1, y2 = (int(match[f"fy{i}"] or match[f"year{i}"]) for i in (1, 2))
    if {y1, y2} != rates.keys():
        return False
    first, second = Decimal(match["rate1"]), Decimal(match["rate2"])
    sign = 1 if match["relation"].lower() in {"高于", "above"} else -1
    if sign * (first - second) <= 0 or sign * (rates[y1] - rates[y2]) <= 0:
        return False

    # Filing tables may round more coarsely than the computed ratio. Require
    # the source's actual precision, not a tolerance chosen from the draft.
    quoted = [Decimal(m["amount"].replace(",", "").replace("−", "-"))
              for quotes in binding["sources"].values() for quote in quotes
              for m in NUMBER.finditer(quote.replace("|", " "))
              if m["rate"] in {"%", "％"} and not m["scale"]]
    try:
        return all(any(q == shown and round(rates[y], -q.as_tuple().exponent) == q for q in quoted)
                   for y, shown in ((y1, first), (y2, second)))
    except InvalidOperation:
        return False


def source_attribution(binding, body, sources):
    """Quote a complete disclosed effect instead of endorsing a numeric paraphrase.

    Only allow one unique, sentence-initial anchor with the same annual rate.
    Preserve any remaining clauses, including a comparator from the same receipt.
    """
    year = body["selected_year"]
    text, refs = binding["text"], binding["sources"]
    if not year or len(refs) != 1 or not quantified_attribution(text):
        return None
    # Replacing a multi-clause explanation with a quote can silently remove
    # a condition or a second driver. Leave such cases to strict validation.
    if re.search(r"[，,、：:（）()]", text):
        return None
    key, = refs
    if len(refs[key]) != 1:
        return None
    anchor, = refs[key]
    if explicit_fiscal_years(anchor) != {year}:
        return None

    def amounts(line):
        return [(m["amount"], m["scale"], m["rate"]) for m in NUMBER.finditer(line)
                if m["amount"] != str(year) or m["scale"] or m["rate"]]

    values = amounts(anchor)
    if len(values) != 1 or values[0][2] != "%" or amounts(text) != values:
        return None
    matches = [line.strip() for line in SOURCE_SENTENCES.split(sources[key])
               if " ".join(line.split()).startswith(anchor)]
    if len(matches) != 1:
        return None
    line, = matches
    if len(line) > 700 or not line.endswith((".", "。")) or re.search(r'[\[\];；|“”"]', line):
        return None
    allowed = {f["fact_fy"] for row in body["data"].values() for f in row["operands"]}
    # Exclusions and report mentions can be ignored by the user-query parser.
    # A verbatim supplement must still stay within the verified period set.
    years = {int(y) for y in re.findall(r"(?<!\d)(\d{4})(?!\d)", line)}
    if year not in allowed or not (years | explicit_fiscal_years(line)) <= allowed:
        return None
    suffix = " ".join(line.split())[len(anchor):]
    if suffix[:1].isalnum() or (NUMBER.search(suffix) and not explicit_fiscal_years(suffix)):
        return None
    quoted = f"“{line}”"
    if not verified_attribution(render_claim(quoted, refs), [key], {key: {"text": sources[key]}}):
        return None
    return {**binding, "text": quoted, "sources": {key: [line]}, "source_period": year}
