"""Cross-check equivalent representations within one cited answer section."""

import re
from decimal import ROUND_HALF_UP, Decimal
from itertools import pairwise

from finrag.answering.money_scale import CITATION, NUMBER, decimal_amount

WORDS = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
    "twenty",
]
VALUES = {word: i for i, word in enumerate(WORDS)}
VALUES.update({word: i for i, word in enumerate("零一二三四五六七八九十")})
RATIO = r"([a-z]+|\d{1,3})-for-([a-z]+|\d{1,3})"
SPLIT = re.compile(rf"\b{RATIO}\s+(?:reverse\s+)?stock split\b", re.IGNORECASE)
COUNT = r"(\d{1,3}|[一二三四五六七八九十])"
TRANSLATED = re.compile(
    rf"(?<![\d一二三四五六七八九十]){COUNT}拆{COUNT}\s*[（(]{RATIO}[）)]", re.IGNORECASE
)
GROWTH = re.compile(
    rf"[(（]\s*(?P<now>{NUMBER})\s*[-−]\s*(?P<base>{NUMBER})\s*[)）]\s*[/÷]\s*(?P=base)"
    rf"(?:\s*=\s*(?P<delta>{NUMBER})\s*[/÷]\s*(?P=base))?"
    r"\s*[=≈]\s*(?P<percent>[-+−]?\d{1,7}\.\d{1,6})\s*%[ \t]*(?P<refs>(?:\[E\d+\])+)"
)


# Restrict the check to one stated arithmetic mean and one fully explicit
# percentage equation. Never evaluate model text, or silently pick a number.
RATE = r"[-+−]?\d{1,7}(?:\.\d{1,6})?"
MEAN_LABEL = r"(?:算术平均(?:值|数)?|arithmetic mean)"
MEAN_CLAIM = re.compile(
    rf"{MEAN_LABEL}\s*(?:约为|为|是|约|is|=|≈)\s*({RATE})\s*%", re.IGNORECASE,
)
MEAN_FORMULA = re.compile(
    rf"{MEAN_LABEL}\s*[=≈]\s*[(（]\s*({RATE}\s*%(?:\s*\+\s*{RATE}\s*%){{1,11}})"
    rf"\s*[)）]\s*[/÷]\s*(\d{{1,2}})\s*[≈=]\s*({RATE})\s*%", re.IGNORECASE,
)


def conflicting_mean(text):
    """Reject only a local contradiction beyond the precision of both printed figures."""
    claims = MEAN_CLAIM.findall(text)
    formulas = MEAN_FORMULA.findall(text)
    if len(claims) != 1 or len(formulas) != 1 or len(re.findall(MEAN_LABEL, text, re.IGNORECASE)) != 2:
        return False
    terms, divisor, result = formulas[0]
    if terms.count("%") != int(divisor):
        return True
    a, b = (Decimal(value.replace("−", "-")) for value in (claims[0], result))
    tolerance = sum(Decimal(1).scaleb(v.as_tuple().exponent) for v in (a, b)) / 2
    return abs(a - b) > tolerance


def count(token):
    return int(token) if token.isdecimal() else VALUES.get(token.lower())


def adjacent_values(line, pair):
    if "|" not in line or "(" in line:
        return False
    cells = [cell.strip() for cell in line.split("|") if cell.strip() not in ("", "$")]
    return pair in pairwise(cells)


def reconcile_numbers(text, sources):
    """Preserve uncertain readings. Only modify a locally proven contradiction."""
    changes = []
    matches = list(TRANSLATED.finditer(text))
    if len(matches) == 1:
        m = matches[0]
        left, right, new, old = map(count, m.groups())
        sentence = re.split(r"[。！？\n]", text[m.end() :], maxsplit=1)[0]
        citations = CITATION.findall(sentence)
        ratios = {
            tuple(map(count, pair))
            for key in citations
            for pair in SPLIT.findall(sources.get(key, ""))
        }
        if (
            new
            and old
            and new > old
            and (left, right) == (new, old)
            and ratios == {(new, old)}
            and not re.search(r"不是|并非|误写|错误|不应", text[: m.start()])
        ):
            replacement = f"每{old}股拆为{new}股"
            changes.append(
                {
                    "kind": "stock_split",
                    "original": text[m.start() : m.end(2)],
                    "replacement": replacement,
                    "citations": citations,
                }
            )
            text = text[: m.start()] + replacement + text[m.end(2) :]

    # One displayed formula, one signed result and both exact amounts on a
    # single cited row. A reported percentage at another precision stays intact.
    formulas = list(GROWTH.finditer(text))
    if len(formulas) != 1:
        return text, changes
    f = formulas[0]
    now, base = decimal_amount(f["now"]), decimal_amount(f["base"])
    if base <= 0 or now < 0 or (f["delta"] and decimal_amount(f["delta"]) != now - base):
        return text, changes
    citations = CITATION.findall(f["refs"])
    if not any(
        adjacent_values(line, (f["now"], f["base"]))
        for key in citations
        for line in sources.get(key, "").splitlines()
    ):
        return text, changes
    original = decimal_amount(f["percent"])
    unit = Decimal(1).scaleb(original.as_tuple().exponent)
    computed = ((now - base) * 100 / base).quantize(unit, rounding=ROUND_HALF_UP)
    if abs(computed - original) != unit or computed * original <= 0 or f["percent"].startswith("+"):
        return text, changes
    # Only update the equation and a matching headline growth claim.
    value = re.compile(rf"(?<![\d.+−-]){re.escape(f['percent'])}(?=\s*%)")
    spans = list(value.finditer(text))
    if len(spans) > 2 or any(
        v.start() != f.start("percent")
        and not re.search(
            r"(?:同比增长|同比增速|增长率|增长|YoY|growth)(?:为|约|约为|:|：)?\s*$",
            text[: v.start()],
            re.IGNORECASE,
        )
        for v in spans
    ):
        return text, changes
    corrected = format(computed, "f")
    changes.append(
        {
            "kind": "growth_rounding",
            "original": f["percent"],
            "replacement": corrected,
            "citations": citations,
        }
    )
    return value.sub(corrected, text), changes
