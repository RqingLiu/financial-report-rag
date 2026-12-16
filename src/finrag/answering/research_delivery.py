"""Conservative, source-bound edits to supported Research answers before rendering."""

import re

from finrag.answering.money_scale import CITATION, SOURCE, TARGET

# A unit note can only be redundant when no bare amount depends on it.
UNIT = r"(?:万亿|十亿|千万|百万|亿|万|千)?\s*(?:美元|USD)"
UNIT_NOTE = re.compile(
    rf"(?:^|[；，])(?:金额|货币)(?:的)?单位\s*(?:均为|为|是|[：:])?\s*{UNIT}"
    rf"(?:，除(?:文中)?(?:标注|注明)的{UNIT}外)?。?$"
)
NON_AMOUNT = re.compile(
    r"\bFY\s*\d{2,4}(?!\d)|(?<!\d)(?:19|20)\d\d(?:-\d\d-\d\d|(?=\s*(?:年|至\s*\d{4}\s*年)))"
    r"|\d{1,2}\s*[月日]|\d+(?:\.\d+)?\s*[%％]|10-K\b", re.IGNORECASE | re.ASCII,
)
DATE_LIST = re.compile(r"(?P<label>(?:期末|截止|结束)日不同)(?:（(?P<bracket>[^（）\n]+)）|：(?P<inline>[^。\n]+))")
DATE_PAIR = re.compile(r"(.{1,48}?)\s*(?:为|截至)?\s*(\d{4}-\d{2}-\d{2})((?:\[E\d+\])*)")
# Only an uncited, terminal collective restatement is eligible. Never discard
# an independently supported comparison, an amount, or an intervening clause.
COLLECTIVE = re.compile(
    r"[，。；](?:且|并且|同时)?(?:两者|二者|两家公司|双方)?(?:都|均)"
    r"(?:只|仅)?(?:覆盖|涉及|涵盖|适用于|包括)"
    r"(?:一?部分(?P<after>[\u4e00-\u9fff/／、]{2,48}?)|"
    r"(?P<before>[\u4e00-\u9fff/／、]{2,48}?)中?的一?部分(?:子集)?)"
    r"(?:，而非全部(?:该类)?(?:资产|项目|业务|设备)?)?。?$"
)
QUALIFIER = re.compile(r"(部分|某些|一些|特定|少数)|(所有|全部)")


def _self_labeled(text):
    if "|" in text or not TARGET.search(text) or re.search(r"欧元|英镑|港元|人民币|日元|[一二三四五六七八九]百?万", text):
        return False
    rest = SOURCE.sub("", TARGET.sub("", CITATION.sub("", text)))
    return not re.search(r"\d|[$€£¥]", NON_AMOUNT.sub("", rest))


def _trim_collective(text, issuers, aliases):
    """Require separate citations for the same objects with different qualifiers."""
    tail = COLLECTIVE.search(text)
    if not tail or len(set(aliases.values()) - {None}) != 2:
        return text
    objects = re.split(r"[/／、和及与]", tail["before"] or tail["after"])
    if not all(len(word) >= 2 for word in objects):
        return text
    prefix = text[:tail.start()]
    qualifications = {}
    for clause in re.split(r"[。；\n]", prefix):
        owners = {issuers.get(ref) for ref in CITATION.findall(clause)}
        if len(owners) != 1 or not all(word in clause for word in objects):
            continue
        ticker = owners.pop()
        if {issuer for name, issuer in aliases.items() if name in clause} != {ticker}:
            continue
        # Compare where a qualifier is attached, not just whether one occurs.
        labels = []
        for word in objects:
            match = QUALIFIER.search(clause[max(0, clause.index(word) - 2):clause.index(word)])
            labels.append(match.lastindex if match else None)
        if any(labels):
            qualifications[ticker] = tuple(labels)
    if len(qualifications) != 2 or len(set(qualifications.values())) != 2:
        return text
    return prefix + "。"


def _trim_dates(text, prior, aliases, evidence):
    """Collapse a list only after each issuer's exact cited fiscal close is visible."""
    def replace(match):
        content = match["bracket"] or match["inline"]
        items = re.split("[，；、]", content)
        seen = set()
        for item in items:
            pair = DATE_PAIR.fullmatch(item.strip())
            if not pair:
                break
            name, date, refs = pair.groups()
            ticker = aliases.get(name)
            if not ticker or ticker in seen:
                return match[0]
            bound = {
                ref for ref, e in evidence.items()
                if e.get("ticker") == ticker and e.get("period_end") == date
                and re.search(re.escape(name) + r"[^。；\n]{0,60}" + date + r"(?:\[E\d+\])*"
                              + re.escape(f"[{ref}]"), prior)
            }
            if not bound or not set(CITATION.findall(refs)) <= bound:
                return match[0]
            seen.add(ticker)
        if len(seen) < 2 or (match["bracket"] and len(seen) != len(items)):
            return match[0]
        end = sum(map(len, items[:len(seen)])) + len(seen) - 1
        return match["label"] + content[end:]

    return DATE_LIST.sub(replace, text)


def _redundant_scope(note, body, filings, question, inherited):
    """Only suppress filing metadata that already has an explicit, unique binding."""
    compact = re.sub(r"\s", "", note).rstrip("。")
    normalized = re.sub(r"\s", "", body)
    if not filings or not all(key in normalized for key in filings):
        return False
    if len(filings) == 1 and inherited and re.fullmatch(
        r"(?:[“「]?(?:这份|该|上述)(?:年报|财报|报告)[”」]?|用户|问题)?"
        r"未(?:给出|指定|提供)(?:文档|报告)(?:ID|编号)，(?:按|沿用)"
        + re.escape(next(iter(filings))) + r"10-K处理", compact,
    ):
        return True
    source, _, echo = compact.partition("；")
    if echo:
        # A stated omission is only a format echo if the user excluded it.
        skip = re.fullmatch(r"未(重列|重复|列出)([\u4e00-\u9fff]{1,12}?)(?:影响)?", echo)
        if not skip or not re.search(r"(?:别|不要|无需)" + skip[1] + skip[2], question):
            return False
    match = re.fullmatch(r"仅(?:依据|根据|使用)(.+?)(?:的披露|的证据)?", source)
    if not match:
        return False
    keys = {re.sub(r"(?:年报|10-K)$", "", part) for part in re.split(r"[与和、]", match[1])}
    return keys == set(filings)


def _filing_scope(body, evidence, aliases, intent):
    """Only one cited filing matching the carried issuer and year can resolve a reference."""
    filings = set()
    for ref in set(CITATION.findall(body)):
        source = evidence[ref]
        ticker, year = source.get("ticker"), source.get("fiscal_year")
        if not ticker or not year or not source.get("document_id"):
            return set(), False
        name = next((name for name, owner in aliases.items()
                     if owner == ticker and f"{name} FY{year}" in body), ticker)
        filings.add(f"{name}FY{year}")
    documents = {e.get("document_id") for e in evidence.values()}
    inherited = (
        len(documents) == 1 and bool(intent.get("history_source_turn_ids"))
        and {e.get("ticker") for e in evidence.values()} == set(intent.get("tickers") or ())
        and {e.get("fiscal_year") for e in evidence.values()} == set(intent.get("fact_years") or ())
    )
    return filings, inherited


def refine_research_delivery(answer, data):
    """Edit the structured response once, keeping the provider receipt immutable."""
    if any(s.status != "supported" or s.missing_evidence for s in answer.sections):
        return []
    evidence = {e["citation"]: e for e in data["runtime_evidence"]}
    issuers = {key: e.get("ticker") for key, e in evidence.items()}
    companies = data["plan"].get("companies", [])
    aliases = {}
    for company in companies:
        ticker = company.get("ticker")
        for name in (company.get("source_mention"), ticker):
            if name and ticker:
                aliases[name] = ticker if aliases.get(name, ticker) == ticker else None
    edits, bodies = [], []
    for section in answer.sections:
        ids = section.need_ids if hasattr(section, "need_ids") else [section.need_id]
        text = _trim_collective(section.answer, issuers, aliases)
        if text != section.answer:
            edits.append({"decision": "issuer_qualifiers", "needs": ids})
        revised = _trim_dates(text, "\n".join(bodies), aliases, evidence)
        if revised != text and CITATION.search(revised):
            edits.append({"decision": "repeated_dates", "needs": ids})
            text = revised
        if text != section.answer:
            # Only remove references discarded by our own post-validation edit.
            kept_ids = set(CITATION.findall(text))
            section.citations = [key for key in section.citations if key in kept_ids]
            section.answer = text
        bodies.append(text)
    body = "\n".join(bodies)
    intent = (data.get("conversation_resolution") or {}).get("intent") or {}
    filings, inherited = _filing_scope(body, evidence, aliases, intent)
    question = data["inputs"]["original_question"]
    labeled = not re.search(r"单位|量级|\bunits?\b", question, re.IGNORECASE) and _self_labeled(
        "\n".join([body, *answer.limitations])
    )
    kept = []
    for index, original in enumerate(answer.limitations):
        note = _trim_dates(original, body, aliases, evidence)
        if note != original:
            edits.append({"decision": "repeated_dates", "limitation": index})
        if labeled and (unit_note := UNIT_NOTE.search(note)) and not re.search(r"原表|原文|列报|原始", note):
            note = note[:unit_note.start()] + "。" if unit_note.start() else ""
            edits.append({"decision": "inline_amount_units", "limitation": index})
        if not note:
            continue
        if note.rstrip("。") in re.split(r"[。\n]", body) or _redundant_scope(
            note, "\n".join([body, *kept]), filings, question, inherited,
        ):
            edits.append({"decision": "repeated_scope", "limitation": index})
            continue
        kept.append(note)
    answer.limitations = kept
    return edits
