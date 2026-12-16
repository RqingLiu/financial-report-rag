"""Normalize an unambiguous cited USD amount whose scale was mistranscribed."""

import re
from decimal import Decimal

NUMBER = r"[+−-]?(?:\d{1,3}(?:,\d{3}){1,4}|\d{1,15})(?:\.\d{1,10})?"
SOURCE = re.compile(
    rf"(?<![A-Za-z0-9.])(?:US\s*\$|USD\s*\$?\s*|(?<![A-Z])\$)\s*"
    rf"(?P<amount>{NUMBER})\s+(?P<scale>thousand|million|billion|trillion)\b",
    re.IGNORECASE,
)
SCALE_WORD = r"万亿|十亿|千万|百万|亿|万|千"
SHARED_USD = re.compile(
    rf"(?<![0-9.,]){NUMBER}\s*(?:{SCALE_WORD})"
    rf"(?=\s*(?:和|与|及|、|至|到)\s*{NUMBER}\s*(?:{SCALE_WORD})\s*(?:美元|USD))",
    re.IGNORECASE | re.ASCII,
)
TARGET = re.compile(
    rf"(?<![0-9.,])(?P<amount>{NUMBER})(?![0-9]|[.,][0-9])\s*"
    rf"(?P<scale>{SCALE_WORD})\s*(?:美元|USD)(?![A-Za-z])",
    re.IGNORECASE | re.ASCII,
)
CITATION = re.compile(r"\[(E[1-9][0-9]*)\]")
ENDING = re.compile(r"[。！？；\n]|[!?;]|\.(?=\s|$)")
SOURCE_SCALE = {"thousand": 3, "million": 6, "billion": 9, "trillion": 12}
TARGET_SCALE = {"千": 3, "万": 4, "百万": 6, "千万": 7, "亿": 8, "十亿": 9, "万亿": 12}


def decimal_amount(text):
    return Decimal(text.replace(",", "").replace("−", "-"))


def reconcile_operand_scales(sentence, sources, operands):
    """Require both a cited source and an independent same-filing Data operand."""
    if not operands:
        return sentence, []
    expanded = SHARED_USD.sub(r"\g<0>美元", sentence)
    revised, changes = recover_money_scale(expanded, sources)
    if not changes:
        return sentence, []
    for change in changes:
        mention = TARGET.fullmatch(change["original"])
        number = decimal_amount(mention["amount"])
        fixed = decimal_amount(change["new_amount"]).scaleb(TARGET_SCALE[mention["scale"]])
        original = number.scaleb(TARGET_SCALE[mention["scale"]])
        if not number:
            return sentence, []
        precision = abs(fixed / number) * Decimal(1).scaleb(number.as_tuple().exponent) / 2
        if original in operands or not any(abs(fixed - value) <= precision for value in operands):
            return sentence, []
    return revised, changes


def recover_money_scale(text, sources):
    """Correct same-mantissa USD conversions only with adjacent, unambiguous citations."""
    adjustments, replacements = [], []
    matches = list(TARGET.finditer(text))
    for index, match in enumerate(matches):
        end = min(matches[index + 1].start() if index + 1 < len(matches) else len(text), match.end() + 96)
        adjacent = ENDING.split(text[match.end():end], maxsplit=1)[0]
        citations = list(dict.fromkeys(CITATION.findall(adjacent)))
        if not citations and index + 1 < len(matches) and end == matches[index + 1].start():
            # A single trailing citation can support amounts compared in one sentence.
            tail = ENDING.split(text[match.end():match.end() + 180], maxsplit=1)[0]
            if len(tail) > len(adjacent):
                shared = list(dict.fromkeys(CITATION.findall(tail)))
                if len(shared) == 1:
                    citations = shared
        if not citations:
            continue
        amount = decimal_amount(match["amount"])
        exponent = TARGET_SCALE[match["scale"]]
        asserted = amount.scaleb(exponent)
        # Only direct, explicit currency spans are admitted. A different reported
        # currency, a table cell with omitted units or a rounded guess is skipped.
        mentions = {
            (decimal_amount(candidate["amount"]), SOURCE_SCALE[candidate["scale"].casefold()])
            for eid in citations
            for candidate in SOURCE.finditer(sources.get(eid, ""))
        }
        if any(value.scaleb(scale) == asserted for value, scale in mentions):
            continue
        same_mantissa = {value.scaleb(scale) for value, scale in mentions if value == amount}
        if len(same_mantissa) != 1:
            continue
        correct, = same_mantissa
        display = f"{correct.scaleb(-exponent):,f}"
        replacements.append((match.start("amount"), match.end("amount"), display))
        adjustments.append({"original": match[0], "new_amount": display, "citations": citations})
    for start, end, value in reversed(replacements):
        text = text[:start] + value + text[end:]
    return text, adjustments
