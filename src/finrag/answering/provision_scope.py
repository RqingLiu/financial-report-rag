"""Keep a filing's aggregate inventory releases separate from individual charges."""

import re

from finrag.answering.money_scale import (
    CITATION,
    SOURCE,
    SOURCE_SCALE,
    TARGET,
    TARGET_SCALE,
    decimal_amount,
)

PROVISION_FOCUS = re.compile(
    r"计提|转回|冲回|拨回|减记|减值|存货跌价|库存跌价|拨备"
    r"|\b(?:provisions?|reversals?|reversed|impairments?|write[- ]downs?|write[- ]offs?|net charges?)\b",
    re.IGNORECASE,
)


def provision_requested(data):
    return any(PROVISION_FOCUS.search(text) for text in (
        data["inputs"]["original_question"], *(need["description"] for need in data["plan"]["needs"]),
    ))


SOURCE_SENTENCE = re.compile(r"(?<=[。！？.!?])\s+|\n+")
CLAUSE_END = re.compile(r"[。！？；;!?\n]|\.(?=\s|$)|(?<=\])(?:，|,(?=\s))")
RELEASE = re.compile(r"转回|冲回|计提释放|释放调整|拨回|\b(?:provision release|reversal|reversed)\b", re.IGNORECASE)
AGGREGATE_ACTIVITY = re.compile(
    r"\bsales? of (?:previously )?(?:reserved|written[- ]down) (?:inventory|items)"
    r"|\bsettlements? of (?:excess )?(?:inventory )?purchase (?:obligations?|commitments?)"
    r"|\b(?:company[- ]wide|consolidated) (?:inventory |provision )?(?:reversals?|releases?)\b",
    re.IGNORECASE,
)
NARROW_RELEASE = re.compile(
    r"(?:均|分别|各自|都|两笔|各笔|每笔).{0,18}(?:释放|转回|冲回|拨回)"
    r"|(?:该笔|这笔|该(?:产品|型号|系列|批次))[^。；;]{0,28}(?:释放|转回|冲回|拨回)"
    r"|\b(?:both|each)\b.{0,35}\b(?:reversed|were released|reversals?)\b",
    re.IGNORECASE,
)
PRODUCT_IDENTIFIER = re.compile(
    r"(?<![A-Za-z0-9])(?!(?:FY|CY|Q)\d+(?![A-Za-z0-9]))[A-Z]{1,8}\d{1,6}[A-Z]{0,5}(?![A-Za-z0-9])"
)
UNBOUND_INCLUSION = re.compile(r"[（(](?:(?:含|包括|计入)(?:其|该项)?(?:后续)?(?:计提)?(?:释放|转回|冲回|拨回)"
                               r"(?:金额|调整|影响)?|including (?:subsequent )?(?:releases?|reversals?))[）)]",
                               re.IGNORECASE)
EXPLANATION_PREFIX = re.compile(r"^\s*(?:理由\s*[:：])?(?:\([0-9]{1,2}\)|（[0-9]{1,2}）)")
DECLARED_AGGREGATE = re.compile(r"公司(?:合计|整体|层面)|合并口径|\b(?:aggregate|company[- ]wide)\b", re.IGNORECASE)
COMBINED_INCLUSION = re.compile(
    r"^((?:本次|上述|两笔)?(?:已入账)?(?:费用|计提)(?:均)?(?:为|是)(?:历史)?(?:费用|计提))"
    r"[（(](?:含|包括)(?:后续)?(?:释放|转回|冲回)[/／](?:释放|转回|冲回)[）)]"
)


def usd_mentions(text):
    for expression, scales in ((TARGET, TARGET_SCALE), (SOURCE, SOURCE_SCALE)):
        for match in expression.finditer(text):
            exponent = scales[match["scale"].casefold()]
            yield decimal_amount(match["amount"]).scaleb(exponent), match[0]


def cited_product_release(products, amounts, ids, sources):
    """Accept a separately named release when the same cited sentence establishes it."""
    return len(products) == 1 and amounts <= {
        amount for citation in ids for sentence in SOURCE_SENTENCE.split(sources.get(citation, ""))
        if RELEASE.search(sentence) and products <= set(PRODUCT_IDENTIFIER.findall(sentence))
        and not AGGREGATE_ACTIVITY.search(sentence)
        for amount, _ in usd_mentions(sentence)
    }


def correct_release_scope(text, sources):
    """Normalize only claims whose cited amount is an explicit aggregate release."""
    if not RELEASE.search(text):
        return text, []
    aggregates = {
        citation: {amount for sentence in SOURCE_SENTENCE.split(source)
                   if RELEASE.search(sentence) and AGGREGATE_ACTIVITY.search(sentence)
                   for amount, _ in usd_mentions(sentence)}
        for citation, source in sources.items()
    }
    pieces, changes = [], []
    start, preceding_aggregate, labeled = 0, False, False
    for end in [*(m.end() for m in CLAUSE_END.finditer(text)), len(text)]:
        clause = text[start:end]
        start = end
        if not clause:
            continue
        ids = list(dict.fromkeys(CITATION.findall(clause)))
        matches = {}
        if RELEASE.search(clause):
            for amount, display in usd_mentions(clause):
                for eid in ids:
                    if amount in aggregates.get(eid, ()):
                        matches.setdefault(amount, (display, eid))
        products = set(PRODUCT_IDENTIFIER.findall(CITATION.sub("", clause)))
        if matches and products and cited_product_release(products, matches.keys(), ids, sources):
            matches.clear()
        if matches and (NARROW_RELEASE.search(clause) or products):
            prefix = EXPLANATION_PREFIX.match(clause)
            values = "、".join(f"{display}[{eid}]" for display, eid in matches.values())
            separator = clause[-1] if clause[-1] in ";；,，\n" else "。"
            pieces.append(
                (prefix[0] if prefix else "")
                + f"年报披露{values}为库存相关转回合计，证据未给出各产品的分摊{separator}"
            )
            changes.append({"decision": "aggregate_release_scope_restored", "citations": [eid for _, eid in matches.values()]})
            labeled = True
        elif matches and not labeled and not DECLARED_AGGREGATE.search(clause):
            end_mark = clause[-1] if CLAUSE_END.fullmatch(clause[-1]) else ""
            stem = clause[:-1] if end_mark else clause
            pieces.append(f"{stem}（该转回为公司合计，单项分摊未核实）{end_mark}")
            changes.append({"decision": "aggregate_release_scope_labeled", "citations": [eid for _, eid in matches.values()]})
            labeled = True
        elif preceding_aggregate and not ids and UNBOUND_INCLUSION.search(clause):
            pieces.append(UNBOUND_INCLUSION.sub("", clause))
            changes.append({"decision": "unsupported_release_inclusion_removed", "citations": []})
        else:
            pieces.append(clause)
        preceding_aggregate = bool(matches)
    return "".join(pieces), changes
