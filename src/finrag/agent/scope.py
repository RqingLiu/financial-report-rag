"""Catalog-bound alias spans and conservative explicit report-year constraints.

This recognizes explicit FY syntax, not arbitrary financial-period semantics. Ambiguities
still need clarification/held-out tests; it never invents issuer aliases from model output.
"""

import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

YEAR = re.compile(
    r"(?<![A-Za-z0-9_])FY\s*(20\d{2})(?:\s*[-–—~至到]\s*(?:FY\s*)?(20\d{2}))?", re.IGNORECASE
)
EXCLUDE = re.compile(
    r"(?:不要|排除|不含|不包括|excluding\s+|exclude\s+|except\s+)\s*$", re.IGNORECASE
)


FACT_YEAR = re.compile(
    r"(?<![A-Za-z0-9_])(?:FY|fiscal\s+year|财年)\s*(20\d{2}|\d{2})(?!\d)"
    r"|(?<![0-9])(20\d{2})\s*财年",
    re.IGNORECASE,
)


def explicit_fiscal_years(text):
    """Conservative fact-FY anchors from the current user text."""
    years = set()
    for match in FACT_YEAR.finditer(text):
        named_report = REPORT_NAME.match(text, match.end()) or re.match(
            r"\s*(?:的\s*)?report\b", text[match.end():], re.IGNORECASE
        )
        if named_report or EXCLUDE.search(text[: match.start()]):
            continue
        raw = match[1] or match[2]
        years.add(int(raw) + (2000 if len(raw) == 2 else 0))
    return years


def alias_spans(text, companies):
    spans = []
    for ticker, row in companies.items():
        for alias in {ticker, row["name"], *row["aliases"]}:
            if alias:
                pattern = rf"(?<![A-Za-z0-9_]){re.escape(alias)}(?![A-Za-z0-9_])"
                spans.extend(
                    (m.start(), m.end(), ticker) for m in re.finditer(pattern, text, re.IGNORECASE)
                )
    return sorted(set(spans))


REPORT_NAME = re.compile(
    r"\s*(?:的\s*)?(?:那份\s*)?(?:(?:Form\s+)?(?P<form>10-K(?:/A)?)(?![A-Za-z0-9/])"
    r"|年报|年度报告|annual\s+report\b)", re.IGNORECASE,
)
ONLY = r"(?:只用|仅用|仅依据|只依据|仅使用|只使用|仅根据|仅凭|只看|仅看|use only|using only|only use|only from|solely from)"
EXCLUSIVE_REPORT = re.compile(
    ONLY + r"\s*(?:the\s+)?FY\s*(20\d{2})" + REPORT_NAME.pattern, re.IGNORECASE,
)
SINGLE_SOURCE = re.compile(EXCLUSIVE_REPORT.pattern + r"\s*[,，:：]", re.IGNORECASE)
FORM = re.compile(r"(?<![a-z0-9])10-K(?:/A)?(?![a-z0-9/])", re.IGNORECASE)


def source_clause(text, companies):
    """Strip only catalog aliases from a source qualifier, never arbitrary intervening words."""
    spans = alias_spans(text, companies)
    chars = list(text)
    for start, end, _ in spans:
        chars[start:end] = " " * (end - start)
    return re.sub(r"(?<=\s)(?:的|and\b|与|和|及|、|'s|’s)(?=\s)", lambda m: " " * len(m[0]),
                  "".join(chars), flags=re.IGNORECASE)


class FilingPreference(BaseModel):
    """A user-backed proposal, never a document identifier or a permission."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    ticker: str
    report_fy: int
    version: Literal["original", "amended", "compare"]
    quote: str = Field(min_length=1, max_length=500)

    @property
    def forms(self):
        return {"original": {"10-K"}, "amended": {"10-K/A"}, "compare": {"10-K", "10-K/A"}}[self.version]


def normalized_forms(text):
    return re.sub(r"(?<![a-z0-9])10[-‐‑–— ]?k(?=/a\b|[^a-z0-9]|$)", "10-K", text, flags=re.IGNORECASE)


EXCLUDED_FORM = re.compile(
    r"(?:别|不要|排除|不含|不包括|exclud(?:e|ing)|except)\s*(?:使用|用|form)?\s*$", re.IGNORECASE,
)


def literal_versions(text, companies, planned):
    """Bind literal SEC identifiers. Semantic preferences only narrow this set."""
    qualifier = source_clause(text, companies)
    only = bool(re.search(r"(?<!不)(?<!not )" + ONLY, qualifier, re.IGNORECASE))
    named, excluded = defaultdict(set), defaultdict(set)
    bound = set()
    for year in FACT_YEAR.finditer(text):
        suffix = REPORT_NAME.match(text, year.end())
        if not suffix:
            continue
        if suffix["form"]:
            bound.add(suffix.start("form"))
        raw = year[1] or year[2]
        fy = int(raw) + (2000 if len(raw) == 2 else 0)
        prefix = qualifier[:year.start()]
        if re.search(r"(?:不只用|不仅用|not only|do not use only)\s*$", prefix, re.IGNORECASE):
            continue
        dest = excluded if EXCLUDED_FORM.search(prefix) else named
        dest[fy].add((suffix["form"] or "").upper())
    for match in FORM.finditer(text):
        if match.start() in bound:
            continue
        prefix = qualifier[:match.start()]
        dest = excluded if EXCLUDED_FORM.search(prefix) else named
        for fy in {y for _, y in planned}:
            dest[fy].add(match.group().upper())
    return named, excluded, only


@dataclass(frozen=True)
class SourceConstraint:
    """Resolved filing identities. An empty constrained set must never mean 'all'."""
    document_ids: tuple[str, ...]
    reason: str
    as_of: str
    ambiguous_version: bool = False
    semantic_version_documents: tuple[str, ...] = ()

    @classmethod
    def resolve(cls, request, catalog, companies, *, targets=None):
        text = normalized_forms(request.question)
        confirmed = (request.confirmed_context or {}).get("report_document_id")
        inherited = getattr(request, "_source_documents", None)
        preferences = getattr(request, "_filing_preferences", ())
        planned = {(c.ticker, y) for c in companies for y in c.report_years}
        if not (confirmed or inherited is not None or preferences or REPORT_NAME.search(text)):
            return None
        named, excluded, only = literal_versions(text, catalog.companies, planned)
        if not (named or excluded or confirmed or inherited is not None or preferences):
            return None
        rules, semantic_pairs = {}, set()
        for rule in preferences:
            pair = (rule.ticker, rule.report_fy)
            quote = normalized_forms(rule.quote)
            issuers = {ticker for _, _, ticker in alias_spans(quote, catalog.companies)}
            explicit = {v.upper() for v in FORM.findall(quote)}
            quote_years, quote_excluded, _ = literal_versions(quote, catalog.companies, planned)
            anchors = {int(m[1] or m[2]) for m in FACT_YEAR.finditer(quote)}
            anchors = {y if y >= 100 else y + 2000 for y in anchors}
            if (not quote.strip() or quote not in text or pair not in planned or pair in rules
                    or (quote_years and rule.report_fy not in quote_years)
                    or (anchors and rule.report_fy not in anchors)
                    or (len(issuers) > 1 and len(explicit) > 1)
                    or (issuers and rule.ticker not in issuers)
                    or (explicit and not quote_excluded and explicit != rule.forms)
                    or (len(named.get(rule.report_fy, set()) - {""}) > 1
                        and rule.version != "compare" and issuers != {rule.ticker})):
                return cls((), "invalid_source_binding", str(request.as_of))
            rules[pair] = rule.forms
            # A quote proves provenance. It cannot independently validate the
            # meaning of a colloquial edition preference.
            if not explicit and not confirmed:
                semantic_pairs.add(pair)
        reason = ("confirmed_document" if confirmed else "supervisor_preference"
                  if preferences else "supervisor_handoff"
                  if inherited is not None else "named_annual_filing")
        cutoff = str(request.as_of)
        owners = {t for t, _ in planned} if targets is None else set(targets)
        allowed = set()
        ambiguous = False
        if any(y not in {fy for _, fy in planned} for y in named):
            return cls((), "unplanned_report_year", cutoff)
        constrained = {ticker for ticker, _ in rules}
        for ticker, year in planned:
            if ticker not in owners or (ticker in constrained and (ticker, year) not in rules):
                continue
            if named and year not in named:
                continue
            versions = named.get(year, set()) - {""}
            requested = rules.get((ticker, year))
            if requested:
                if versions and not requested <= versions:
                    return cls((), "conflicting_versions", cutoff)
                versions = requested
            elif len(versions) > 1:
                return cls((), "unbound_version_comparison", cutoff)
            if only and len(versions) > 1:
                return cls((), "conflicting_versions", cutoff)
            candidates = [
                f for f in catalog.by_company_year.get((ticker, year), ())
                if f.filed_at <= cutoff and (not confirmed or f.id == confirmed)
                and (inherited is None or f.id in inherited)
                and (not versions or f.form in versions)
                and f.form not in excluded.get(year, ()) and "" not in excluded.get(year, ())
            ]
            if not candidates and not versions and (confirmed or inherited is not None):
                continue
            if not candidates or (versions and {f.form for f in candidates} != versions):
                return cls((), "ambiguous_or_unavailable_filing", cutoff)
            if len(candidates) > 1:
                # Generic report-year discovery may read both versions. It does
                # not prove a unique source for a calculation.
                if only or (versions and len(candidates) != len(versions)):
                    return cls((), "ambiguous_or_unavailable_filing", cutoff)
                ambiguous = True
            allowed.update(f.id for f in candidates)
        if not owners or {catalog.by_id[key].ticker for key in allowed} != owners:
            return cls((), "incomplete_issuer_scope", cutoff)
        semantic = tuple(sorted(key for key in allowed if
                                (catalog.by_id[key].ticker, catalog.by_id[key].fiscal_year) in semantic_pairs))
        return cls(tuple(sorted(allowed)), reason, cutoff, ambiguous, semantic)

    def trace(self, catalog):
        filings = [catalog.by_id[key] for key in self.document_ids]
        return {
            "document_ids": list(self.document_ids), "reason": self.reason, "as_of": self.as_of,
            "ambiguous_version": self.ambiguous_version,
            **({"semantic_version_documents": list(self.semantic_version_documents)}
               if self.semantic_version_documents else {}),
            "filings": [
                {"document_id": f.id, "ticker": f.ticker, "report_fy": f.fiscal_year,
                 "form": f.form, "filed_at": f.filed_at} for f in filings
            ],
        }


def report_year_constraints(text, companies, *, planned=None):
    """Associate explicit company/FY clauses, including shared-prefix/postfix years.

    Process request/background separately from confirmed JSON so serializer key order
    never creates an accidental company-year association. Confirmed scopes are typed.
    """
    required, excluded = defaultdict(set), defaultdict(set)
    for clause in re.split(r"[\n;；。!?！？]", text):
        aliases = alias_spans(clause, companies)
        years = list(YEAR.finditer(clause))
        if not aliases or not years:
            continue
        issuers = {a[2] for a in aliases}
        # With one explicit exclusive source, the comparison columns after the
        # delimiter are fact years. Preserve all checks for exclusions, another
        # named filing, another issuer, ambiguous language or unbound versions.
        pin = SINGLE_SOURCE.search(source_clause(clause, companies))
        if (pin and planned is not None and max(a[1] for a in aliases) <= pin.start(1)
                and not YEAR.search(clause[:pin.start()])
                and not re.search(r"不要|不只|不是|别|排除|不含|不包括|\b(?:not|except|exclud\w*)\b", clause, re.IGNORECASE)
                and not re.search(r"年报|报告|10-K|\breports?\b|\bfilings?\b", clause[pin.end():], re.IGNORECASE)):
            year = int(pin[1])
            if any(planned.get(t) != {year} for t in issuers):
                raise ValueError("exclusive_filing_scope_changed")
            if any(int(m[2] or m[1]) > year or int(m[2] or m[1]) < int(m[1]) for m in years):
                raise ValueError("incompatible_filing_comparison_year")
            years = years[:1]
        all_before = max(m.end() for m in years) <= min(a[0] for a in aliases)
        all_after = min(m.start() for m in years) >= max(a[1] for a in aliases)
        for m in years:
            first, last = int(m[1]), int(m[2] or m[1])
            if last < first or last - first > 19:
                raise ValueError("explicit_fy_range_invalid")
            values = set(range(first, last + 1))
            targets = issuers
            if len(issuers) > 1 and not (all_before or all_after):
                attached = set()
                for start, end, ticker in aliases:
                    gap = clause[end : m.start()] if end <= m.start() else clause[m.end() : start]
                    if re.fullmatch(r"\s*(?:的|在|for|in)?\s*", gap, re.IGNORECASE):
                        attached.add(ticker)
                if len(attached) == 1:
                    targets = attached
                    dest = excluded if EXCLUDE.search(clause[: m.start()]) else required
                    for ticker in targets:
                        dest[ticker].update(values)
                    continue
                distances = {
                    ticker: min(
                        max(start - m.end(), m.start() - end, 0)
                        for start, end, t in aliases
                        if t == ticker
                    )
                    for ticker in issuers
                }
                nearest = min(distances.values())
                targets = {t for t, distance in distances.items() if distance == nearest}
                if len(targets) != 1:
                    raise ValueError("explicit_fy_company_ambiguous")
            dest = excluded if EXCLUDE.search(clause[: m.start()]) else required
            for ticker in targets:
                dest[ticker].update(values)
    return dict(required), dict(excluded)
