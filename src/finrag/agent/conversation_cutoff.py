"""Resolve turn-level disclosure dates and metadata-only filing questions."""

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

DATE = re.compile(
    r"(?<!\d)(\d{4})\s*(?:[-/]|年)\s*(\d{1,2})\s*(?:[-/]|月)\s*(\d{1,2})(?:\s*[日号])?(?!\d)"
)
CUTOFF = re.compile(
    r"(?<!财年)(?<!报告期)(?:截止日|截至日)|披露截止|公开截止|信息截至|资料截至|假设今天|"
    r"(?:信息|资料|披露)(?:范围|窗口)\s*(?:调整到|改回|改为|回到|回到原来的)?\s*截至|"
    rf"截至(?=\s*{DATE.pattern}\s*(?:以前|之前|为止)?\s*(?:已(?:经)?|所)?(?:公开|披露|发布))|"
    r"\b(?:disclosure|filing|information|document)\s+(?:cutoff|cut-off|as of)\b|"
    r"\b(?:assume|pretend) today is\b|"
    r"\b(?:only (?:use|consider)|using only)\s+(?:the\s+)?"
    r"(?:filings|documents|information)\s+(?:public|published|available)\s+(?:on or before|by|as of)\b",
    re.IGNORECASE,
)
REUSE_CUTOFF = re.compile(
    r"(?:沿用|继续使用|继续用|保持|仍用)\s*(?:上轮|上一轮|之前|刚才|同一|相同|这[个一]|那[个一])?"
    r"的?\s*(?:历史|披露|公开|信息|资料)?截止(?:日|日期)?"
    r"|\b(?:keep|reuse|use|stick to)\s+(?:the\s+)?(?:same|previous|last)\s+"
    r"(?:(?:disclosure|filing|information)\s+)?(?:cutoff|cut-off)\b",
    re.IGNORECASE,
)
DATE_AS_CUTOFF = re.compile(
    rf"(?:以|把|将)\s*{DATE.pattern}\s*(?:作为|设为|为)(?:披露|公开|信息|资料)?\s*$"
)
DIRECTION = (
    r"往前|向前|提前|拨早|回拨|往后|向后|推后|推迟|延后|延迟|拨晚|"
    r"earlier|later|back(?:ward)?|forward"
)
CHANGE = re.compile(
    rf"{DIRECTION}|调[到整]|改[为到成]|换[成到]|\b(?:move|shift|change|set)\b", re.IGNORECASE
)
NEGATION = re.compile(
    r"不用|无需|不要|不必|别(?:再|把|将|改|调|提|推|往)|\b(?:don['’]t|do not|no need to|never)\b",
    re.IGNORECASE,
)
COUNT = r"[0-9]{1,3}|[一二两三四五六七八九十]{1,3}|one|two|three"
DELTA = re.compile(
    rf"(?P<before>{DIRECTION})\s*(?:by\s+)?(?P<n1>{COUNT})\s*(?:天|日|days?\b)"
    rf"|(?P<n2>{COUNT})\s*(?:天|日|days?\b)\s*(?P<after>{DIRECTION})",
    re.IGNORECASE,
)
EARLIER = re.compile(r"往前|向前|提前|拨早|回拨|earlier|back", re.IGNORECASE)
REPORT = r"(?:年报|财报|报告|10-K(?:/A)?|annual report|filing|report)"
ELIGIBILITY = re.compile(
    rf"(?:这份|该份|刚才那份|这|该|那)\s*{REPORT}\s*(?:到(?:那天|当天|该日|那时))?"
    r"(?:还算数|还有效|还能用|能用|可用|可以使用|是否可用|是否已公开|已公开|已经公开)"
    r"(?:吗|么|不)?\s*[?？。]?$"
    rf"|(?:was|is|can (?:i|we) use)\s+(?:this|that|the previous)\s+{REPORT}"
    r"(?:\s+(?:still\s+)?(?:available|eligible|public|published))?\s*[?。]?$",
    re.IGNORECASE,
)
FINAL_CLAUSE = re.compile(r"[，,；;。.!！？?](?!\s*$)")


@dataclass(frozen=True)
class CutoffDecision:
    original: date
    effective: date
    reason: str
    source: str = ""
    needs_clarification: bool = False
    source_turn_id: str | None = None

    def trace(self):
        row = {
            "previous_as_of": self.original.isoformat(),
            "effective_as_of": self.effective.isoformat(),
            "reason": self.reason,
            "source_quote": self.source,
            "needs_clarification": self.needs_clarification,
        }
        if self.source_turn_id:
            row["source_turn_id"] = self.source_turn_id
        return row


def days(text):
    if text.isascii() and text.isdigit():
        return int(text)
    counts = dict(zip("一二两三四五六七八九", (1, 2, 2, 3, 4, 5, 6, 7, 8, 9), strict=True))
    counts.update(one=1, two=2, three=3)
    parts = text.lower().split("十")
    if len(parts) == 1:
        return counts.get(parts[0], 0)
    if len(parts) != 2 or any(p and p not in counts for p in parts):
        return 0
    tens, units = parts
    return counts.get(tens, 1) * 10 + counts.get(units, 0)


# Normalize human-readable dates before splitting on commas. Only interpret a
# date as a publication boundary with explicit disclosure language.
NAMED_DATE = re.compile(r"\b([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})\b")
PUBLISHED = re.compile(r"公开|披露|发布|\b(?:published|filed|available)\b", re.IGNORECASE)
BOUNDARY = re.compile(r"(?:及?以前|及?之前|及?为止|不晚于)|\b(?:by|before|no later than|nothing published after)\b", re.IGNORECASE)


def numeric_date(match):
    for fmt in ("%B %d %Y", "%b %d %Y"):
        try:
            return datetime.strptime(" ".join(match.groups()), fmt).date().isoformat()
        except ValueError:
            pass
    return match.group()


def confirms_existing_date(question, quote, effective):
    """An isolated date clause can confirm a known date but cannot set or move it."""
    if quote not in question or question.count(quote) != 1:
        return False
    text = NAMED_DATE.sub(numeric_date, question)
    clause = NAMED_DATE.sub(numeric_date, quote).strip()
    dates = list(DATE.finditer(text))
    if len(dates) != 1 or dates[0].group() not in clause:
        return False
    # Never accept just the date substring in an exclusive or negated condition.
    if clause not in (s.strip() for s in re.split(r"[，,；;。！？?\n]", text)):
        return False
    if not re.fullmatch(rf"(?:截至|站在|as of)\s*{DATE.pattern}", clause, re.IGNORECASE):
        return False
    return tuple(map(int, dates[0].groups())) == (effective.year, effective.month, effective.day)


def resolve_cutoff(question, previous, *, locked=False, previous_turn=None):
    question = NAMED_DATE.sub(numeric_date, question)
    changes = []
    reuse_source = None
    for clause in re.split(r"[，,；;。！？?\n]", question):
        if reuse := REUSE_CUTOFF.search(clause):
            if NEGATION.search(clause):
                return CutoffDecision(previous, previous, "negated_cutoff_change", clause.strip(), True)
            reuse_source = reuse.group()
        marker = CUTOFF.search(clause)
        publication_bound = PUBLISHED.search(clause) and BOUNDARY.search(clause) and DATE.search(clause)
        if not marker and not publication_bound:
            continue
        text = clause.strip() if publication_bound else clause[marker.start():].strip()
        explicit, relative = list(DATE.finditer(text)), list(DELTA.finditer(text))
        if marker and (preceding := DATE_AS_CUTOFF.search(clause[: marker.start()])):
            explicit.append(preceding)
            text = clause[preceding.start() :].strip()
        if (explicit or relative) and NEGATION.search(clause):
            return CutoffDecision(previous, previous, "negated_cutoff_change", clause.strip(), True)
        try:
            if len(explicit) == 1 and not relative:
                value = date(*map(int, explicit[0].groups()))
                if publication_bound and (re.search(r"(?<!or )\bbefore\s*$", text[:explicit[0].start()], re.IGNORECASE)
                                          or re.match(r"\s*之前", text[explicit[0].end():])):
                    value -= timedelta(days=1)
                changes.append((value, "explicit_date", text, None))
            elif len(relative) == 1 and not explicit:
                item = relative[0]
                n = days(item["n1"] or item["n2"])
                direction = item["before"] or item["after"]
                if 1 <= n <= 366:
                    change = -n if EARLIER.fullmatch(direction) else n
                    changes.append((previous + timedelta(days=change), "relative_days", text, None))
                else:
                    return CutoffDecision(previous, previous, "invalid_cutoff_offset", text, True)
            elif explicit or relative or CHANGE.search(text) or re.search(r"\d", text):
                return CutoffDecision(previous, previous, "unresolved_cutoff_change", text, True)
        except (ValueError, OverflowError):
            return CutoffDecision(previous, previous, "invalid_cutoff_date", text, True)
    if reuse_source:
        if previous_turn is None:
            return CutoffDecision(previous, previous, "missing_previous_cutoff", reuse_source, True)
        value, source_id = previous_turn
        changes.append((value, "prior_turn_cutoff", reuse_source, source_id))
    if not changes:
        return CutoffDecision(previous, previous, "conversation_default")
    if len({value for value, _, _, _ in changes}) != 1:
        return CutoffDecision(previous, previous, "conflicting_cutoff_changes", question, True)
    value, reason, source, source_id = changes[0]
    if locked and value != previous:
        return CutoffDecision(previous, previous, "conflicting_current_cutoff", source, True)
    return CutoffDecision(previous, value, reason, source, source_turn_id=source_id)


def is_filing_eligibility(question):
    parts = FINAL_CLAUSE.split(question.strip())
    if not ELIGIBILITY.fullmatch(parts[-1].strip()):
        return False
    for part in parts[:-1]:
        if not part.strip() or REUSE_CUTOFF.fullmatch(part.strip()):
            continue
        marker = CUTOFF.search(part)
        if not marker:
            return False
        text = part[marker.end() :].strip()
        if not text and DATE_AS_CUTOFF.search(part[: marker.start()]):
            continue
        date_change = DATE.search(text) or DELTA.search(text)
        if not date_change or text[date_change.end() :].strip():
            return False
    return True
