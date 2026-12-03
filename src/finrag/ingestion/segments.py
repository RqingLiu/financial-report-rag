"""Derive distinctive business labels from visible, segment-tagged financial rows."""

import re

from lxml import html

from finrag.ingestion.parse import text_content

SEGMENT_AXIS = "us-gaap:statementbusinesssegmentsaxis"
MEMBER = re.compile(r"^[\w.-]+:([A-Za-z][A-Za-z0-9]*?)(?:Segments?)?Member$")
WORDS = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|[0-9]+")
FOOTNOTE = re.compile(r"\s*\([0-9]{1,3}\)\s*$")


def extract_segment_labels(raw, company):
    """Find display labels corroborated by issuer-specific business-segment members."""
    root = html.fromstring(raw)
    contexts = {}
    for context in root.iter("xbrli:context"):
        members = [
            text_content(x)
            for x in context.iter("xbrldi:explicitmember")
            if x.get("dimension", "").lower() == SEGMENT_AXIS
        ]
        if context.get("id") and len(members) == 1:
            contexts[context.get("id")] = members[0]

    known_names = [company.get("ticker", ""), company.get("name", ""), *company.get("aliases", [])]
    # Multi-word branded names can disambiguate an issuer. Bare words such as
    # "Client" or "International" are not meaningful issuer identifiers.
    brands = {
        words[0].lower()
        for name in known_names
        if (words := re.findall(r"[A-Za-z]+", name)) and len(words[0]) >= 3
    }
    labels = {}
    for fact in root.iter("ix:nonfraction"):
        member = contexts.get(fact.get("contextref"), "")
        if member.lower().startswith("us-gaap:") or not (match := MEMBER.fullmatch(member)):
            continue
        cell = next(fact.iterancestors("td", "th"), None)
        row = next(fact.iterancestors("tr"), None)
        if cell is None or row is None or not len(row) or row[0] is cell:
            continue
        if row[0].tag not in {"td", "th"} or any(
            node.get("hidden") is not None
            or re.search(
                r"(?:display:none|visibility:hidden)",
                re.sub(r"\s+", "", node.get("style", "").lower()),
            )
            or node.tag in {"ix:hidden", "ix:header"}
            for node in (row[0], fact, *fact.iterancestors())
        ):
            continue
        label = FOOTNOTE.sub("", text_content(row[0]))
        words = WORDS.findall(match[1])
        full_name = " ".join(words)
        acronym = "".join(w[0] for w in words)
        if re.fullmatch(r"[A-Z]{3,8}", label) and label in {full_name, acronym}:
            labels.setdefault(label, set()).add(member)
        if (
            len(words) >= 2
            and words[0].lower() in brands
            and (label.casefold() == full_name.casefold() or label == acronym)
            and len(full_name) <= 80
        ):
            labels.setdefault(full_name, set()).add(member)
    return {name: next(iter(members)) for name, members in sorted(labels.items()) if len(members) == 1}
