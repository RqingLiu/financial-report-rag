"""Resolve saved comparison scope before any model planning."""

import re
from dataclasses import dataclass

from finrag.agent.conversation_layers import (
    DEFAULT,
    REPLACE,
    authorized_write,
    clarification_options,
    key,
    scope_key,
    select_baselines,
)
from finrag.agent.conversation_planning import PriorUserTurn, clarification_plan
from finrag.agent.planner import Plan
from finrag.agent.presentation import rehydrate_citations
from finrag.agent.scope import explicit_fiscal_years
from finrag.agent.state import (
    BaselineMutation,
    BaselineRegistry,
    ComparisonBasis,
    ConversationTurn,
    EvidenceRef,
    PresentationCitation,
    PresentationSpan,
    ResolvedIntent,
    SavedBaseline,
    TurnResult,
)
from finrag.answering.statement_currency import prove_statement_currency
from finrag.answering.statement_lookup import (
    METRICS as STATEMENT_METRICS,
)
from finrag.answering.statement_lookup import (
    STATEMENT_TITLES,
    titled_statement_values,
)
from finrag.core.files import digest
from finrag.core.models import Block

QUOTED = re.compile(r'「([^」]{1,80})」|“([^”]{1,80})”|"([^"]{1,80})"')
REFERENCE = re.compile(
    r"(?:刚存|已存|存过|存的|保存过|保存的|之前.{0,10}存|默认|旧|原先).{0,20}(?:基准|基线|参照)"
    r"|(?:基准|基线|参照).{0,10}(?:早前|之前|存过)"
    r"|\b(?:saved|stored|default|previous)\s+(?:baseline|benchmark)\b",
    re.IGNORECASE,
)
IGNORE_SAVED = re.compile(
    r"(?:不用|不要|别|忽略|不沿用).{0,14}(?:旧|之前|原先|默认|已存|保存).{0,12}(?:基准|基线|参照)"
    r"|\b(?:don't use|do not use|ignore|without)\s+(?:the\s+)?(?:saved|default|previous)\s+baseline\b",
    re.IGNORECASE,
)
TEMPORARY_YEAR = re.compile(
    r"(?:这次|这轮|本轮|这个问题|临时).{0,18}(?:以|用|按)\s*(FY\s*\d{2,4}).{0,10}(?:基准|基线|参照)"
    r"|\b(?:just this once|for this turn|temporarily)\s+(?:use|take)\s+(FY\s*\d{2,4})\s+as\b",
    re.IGNORECASE,
)
CHOOSE = re.compile(r'^\s*(?:选(?:择)?|用|就用|按|choose|use|pick)\s*', re.IGNORECASE)
CHOICE_SUFFIX = re.compile(
    r"(?:\s*的(?:版本|口径|基准))?\s*(?:吧|就这次|仅本轮|only this time)?\s*[。！？,.!?，]*",
    re.IGNORECASE,
)
METRICS = {
    "revenue": ("合并收入", "合并营收", "合并净收入", "合并净营收", "净营收", "总收入", "总营收",
                "revenue", "net sales"),
    "operating_profit": ("营业利润", "经营利润", "operating income", "operating profit", "income from operations"),
    "net_profit": ("净利润", "净利", "net income", "net profit"),
    "gross_profit": ("毛利润", "毛利", "gross profit"),
}
STATEMENTS = {
    "revenue": STATEMENT_METRICS["总收入"], "operating_profit": STATEMENT_METRICS["经营利润"],
    "net_profit": STATEMENT_METRICS["净利润"], "gross_profit": STATEMENT_METRICS["毛利润"],
}
SCALE = {"千": "thousand", "百万": "million", "十亿": "billion"}
SAVE_NAME = re.compile(
    r'存(?:为|成)|记为|保存(?:为|成)|\b(?:save|store|pin)\s+(?:it\s+)?as\b', re.IGNORECASE,
)
WRITE_DEFAULT = re.compile(
    r"(?:以|用|拿|改用|换成)\s*FY\s*\d{2,4}[^。！？]{0,18}(?:默认基准|长期基准|默认参照)"
    r"|\b(?:use|set|replace with)\s+FY\s*\d{2,4}\s+as\s+(?:the\s+)?default\s+(?:baseline|benchmark)\b",
    re.IGNORECASE,
)
CONSOLIDATED = re.compile(r"合并|公司整体|\b(?:consolidated|company-wide)\b", re.IGNORECASE)
OTHER_BASIS = re.compile(r"重述|季度|分部|\b(?:restated|segment|quarterly)\b", re.IGNORECASE)
WRITE_NEGATION = re.compile(
    r"不要|不用|不必|无需|别|不\s*(?:存|保存|设|用)|\b(?:don't|do not|never|not)\b", re.IGNORECASE,
)
AMOUNT_DIFFERENCE = re.compile(
    r"(?:高|低|多|少|增加|减少|相差|差(?:额)?)(?:了|是)?多少"
    r"|\b(?:how much (?:higher|lower|more|less)|difference in dollars)\b", re.IGNORECASE,
)
COMPLEX_DIFFERENCE = re.compile(
    r"百分|%|增幅|增长率|利润率|占比|原因|为什么|环比|季度|平均|同时|另外还|通胀|汇率|表格|[千亿]美元|百万美元"
    r"|\b(?:why|percent|ratio|quarter|exchange rate|inflation|average|million|billion|thousand)\b",
    re.IGNORECASE,
)


def metric_keys(text):
    folded = key(text)
    return {metric for metric, aliases in METRICS.items() if any(alias in folded for alias in aliases)}


def named_references(question, registry):
    names = [next(group for group in match.groups() if group) for match in QUOTED.finditer(question)]
    if REFERENCE.search(question) and names:
        return tuple(dict.fromkeys(map(key, names)))
    # A quoted label is a reference only when it names a stored entry and is used to compare.
    if re.search(r"比|差额|相比|\bcompar\w*|\bdifference\b", question, re.IGNORECASE):
        existing = {key(entry.name) for entry in registry.entries.values() if entry.name}
        return tuple(dict.fromkeys(key(name) for name in names if key(name) in existing))
    return ()


def pick_mentioned_name(question, choices, registry):
    if exact := choices.get(question.strip()):
        return (exact,)
    if not (start := CHOOSE.match(question)):
        return ()
    remainder = re.split(r"[。！？,.!?，]", question[start.end():], maxsplit=1)[0].strip()
    matches = []
    for label, ident in choices.items():
        entry = registry.entries.get(ident)
        for name in (label, entry.name if entry else None):
            if name and key(remainder).startswith(key(name)) and CHOICE_SUFFIX.fullmatch(
                key(remainder).removeprefix(key(name))
            ):
                matches.append(ident)
    return tuple(dict.fromkeys(matches))


def references_pending_option(question, pending, registry):
    choices = pending.baseline_options
    if pick_mentioned_name(question, choices, registry):
        return True
    fragment = re.split(r"[。！？,.!?，]", CHOOSE.sub("", question), maxsplit=1)[0].strip()
    return any(
        key(fragment).startswith(key(entry.basis.ticker))
        and CHOICE_SUFFIX.fullmatch(key(fragment).removeprefix(key(entry.basis.ticker)))
        for ident in choices.values() if (entry := registry.entries.get(ident))
    )


@dataclass(frozen=True)
class BaselineSelection:
    registry: BaselineRegistry
    recent: tuple[ConversationTurn, ...]

    def applies(self, request, context):
        return bool(
            TEMPORARY_YEAR.search(request.question)
            or IGNORE_SAVED.search(request.question)
            or REFERENCE.search(request.question)
            or named_references(request.question, self.registry)
            or (context.pending_clarification and context.pending_clarification.baseline_options)
        )

    def write(self, request, turn, store, trace):
        command = write_directive(request.question)
        if command is None:
            return None
        action, authorization, name = command
        with trace.stage("conversation_baseline_write", {"command": action, "as_of": str(request.as_of)}) as span:
            result, details = verified_write(
                request, turn, store, self.registry, action, authorization, name,
            )
            span["outputs"] = details
            return result, details.get("evidence", [])

    def resolve(self, request, context, catalog, store, control, trace):
        if not self.applies(request, context):
            return context, None, None
        # A disclosure-date conflict must be handled before reading any baseline pin.
        with trace.stage("conversation_baseline", {"as_of": str(request.as_of)}) as span:
            cutoff = trace.data.get("conversation_cutoff") or {}
            context, plan, details = self._resolve(request, context, catalog, store, control, cutoff)
            span["outputs"] = details
            if options := details.get("choices"):
                trace.data["baseline_clarification"] = options
            calculation = None
            if details.get("decision") == "baseline_selected":
                calculation = calculate_difference(request, context, catalog, store, control, trace)
            return context, plan, calculation

    def _resolve(self, request, context, catalog, store, control, cutoff):
        question = request.question
        inactive = context.model_copy(update={"comparison_status": "inactive", "comparison": None})
        if TEMPORARY_YEAR.search(question) or IGNORE_SAVED.search(question):
            return inactive, None, {"decision": "temporary_year_override"}

        pending = context.pending_clarification
        choices = pending.baseline_options if pending else {}
        choice_ids = ()
        available = None
        prior = None
        explicit_issuers = catalog.mentions(QUOTED.sub("", question))
        if choices:
            choice_ids = pick_mentioned_name(question, choices, self.registry)
            option_issuers = {
                entry.basis.ticker for ident in choices.values()
                if (entry := self.registry.entries.get(ident))
            }
            fragment = re.split(r"[。！？,.!?，]", CHOOSE.sub("", question), maxsplit=1)[0].strip()
            issuer_option = any(
                key(fragment).startswith(key(alias))
                and CHOICE_SUFFIX.fullmatch(key(fragment).removeprefix(key(alias)))
                for ticker in explicit_issuers & option_issuers
                for alias in [ticker, catalog.companies[ticker]["name"], *catalog.companies[ticker]["aliases"]]
                if alias
            )
            if choice_ids or issuer_option:
                prior = next((t for t in self.recent if t.id == pending.originating_turn_id), None)
                if not prior:
                    plan = clarification_plan(request, ["请重述要比较的基准和财年。"], "baseline_request_expired")
                    return inactive, plan, {"decision": "baseline_request_expired"}
                available = set(choices.values())
                if (
                    cutoff.get("reason") == "conversation_default"
                    and not context.cutoff_locked
                    and (not prior.result or prior.result.disclosure_as_of != request.as_of)
                ):
                    plan = clarification_plan(
                        request, ["请确认这次比较的信息披露截止日。"], "baseline_original_cutoff_unbound",
                    )
                    return inactive, plan, {"decision": "baseline_original_cutoff_unbound", "choices": choices}
        if not prior and not (REFERENCE.search(question) or named_references(question, self.registry)):
            return context, None, {"decision": "unrelated_to_pending_baseline"}

        text = prior.input.raw_message if prior else question
        scope = request.confirmed_context or {}
        confirmed = {row["ticker"] for row in scope.get("companies") or []}
        if scope.get("ticker"):
            confirmed.add(scope["ticker"])
        issuers = explicit_issuers or catalog.mentions(QUOTED.sub("", text))
        if len(choice_ids) == 1:
            # An option label includes issuer and metric for display; its identity is server-owned.
            entry = self.registry.entries.get(choice_ids[0])
            issuers = {entry.basis.ticker} if entry else set()
        searchable = QUOTED.sub("", text)
        requested_metrics = metric_keys(searchable)
        businesses = {key(b) for b in catalog.business_mentions(searchable, request.as_of)}
        excluded = set(scope.get("excluded_tickers", []))
        consolidated = CONSOLIDATED.search(searchable)
        candidates = [
            row for row in self.registry.entries.values()
            if (not issuers or row.basis.ticker in issuers)
            and (not confirmed or row.basis.ticker in confirmed)
            and row.basis.ticker not in excluded
            and (not requested_metrics or requested_metrics & metric_keys(row.basis.metric))
            and (not businesses or key(row.basis.business_scope) in businesses)
            and (not consolidated or key(row.basis.business_scope) in {
                "consolidated", "company-wide", "合并", "公司合并", "合并报表", "公司整体",
            })
            and (available is None or row.id in available)
        ]
        names = () if choice_ids else named_references(text, self.registry)
        if not names and not choice_ids and re.search(r"默认|\bdefault\b", searchable, re.IGNORECASE):
            defaults = set(self.registry.defaults.values())
            candidates = [candidate for candidate in candidates if candidate.id in defaults]
        decision, selected = select_baselines(
            self.registry, candidates, names=names, selected_ids=choice_ids,
        )
        if len(selected) != 1 or decision != "baseline_selected":
            if len(selected) > 1:
                decision = "ambiguous_baseline"
            options = clarification_options(selected or candidates)
            question_text = "请选要用的比较基准。" if options else "请确认要用的公司、指标和基准财年。"
            plan = clarification_plan(request, [question_text], decision)
            return inactive, plan, {"decision": decision, "choices": options}

        entry = selected[0]
        pin = entry.source_pin
        document = catalog.by_id.get(entry.basis.source_document_id)
        if (
            pin is None or document is None or pin.document_id != document.id
            or document.ticker != entry.basis.ticker or document.filed_at > str(request.as_of)
            or pin.document_hash != document.sha256
        ):
            return inactive, unavailable(request), {"decision": "baseline_source_unavailable"}
        control.before_sql()
        if not rehydrate_citations({"E1": pin}, request, store):
            return inactive, unavailable(request), {"decision": "baseline_source_unavailable"}

        updates = {"comparison": entry, "comparison_status": "available"}
        if prior:
            updates.update(
                comparison_origin=PriorUserTurn(turn_id=prior.id, question=text),
                comparison_fact_years=sorted(explicit_fiscal_years(text)),
            )
        return context.model_copy(update=updates), None, {
            "decision": "baseline_selected", "baseline_id": entry.id,
            "confirming_turn_id": entry.confirmed_in_turn_id,
            "clarification_turn_id": prior.id if prior else None,
        }


def unavailable(request):
    result = clarification_plan(request, ["请确认基准。"], "baseline_source_unavailable")
    plan = Plan(
        action="insufficient_evidence", as_of=request.as_of, companies=[], period_basis="mixed",
        period_interpretation="baseline_source_unavailable", needs=[], tasks=[],
        limitations=["当前披露截止日或资料范围内，无法复核这个基准的原始财报，暂不能计算差额。"],
    )
    return result.model_copy(update={"research": plan})


def write_directive(question):
    if TEMPORARY_YEAR.search(question):
        return None
    for clause in re.split(r"[。！？?\n]", question):
        if (
            (name := QUOTED.search(clause)) and SAVE_NAME.search(clause[:name.start()])
            and not WRITE_NEGATION.search(clause[:name.start()])
        ):
            return "save", clause, next(group for group in name.groups() if group)
        if WRITE_DEFAULT.search(clause) and DEFAULT.search(clause) and not WRITE_NEGATION.search(clause):
            action = "replace_default" if REPLACE.search(clause) else "save_default"
            return action, clause, None
    return None


def statement_currency(doc, table, labels, scale, amount, named_usd):
    proof = None if named_usd else prove_statement_currency(doc, table, labels, scale, amount)
    return ("USD" if named_usd else proof["currency"] if proof else "printed_dollar"), proof


def statement_evidence(citation, doc, parts, proof):
    return {
        "citation": citation, "document_id": doc.id, "ticker": doc.ticker, "fiscal_year": doc.fiscal_year,
        "filed_at": doc.filed_at, "period_end": doc.period_end, "source_url": doc.source_url,
        "source_spans": [{"block_id": b.id, "start": b.start, "end": b.end} for b in parts],
        "chunk_id": parts[-1].id, "text": "\n\n".join(b.text for b in parts),
        **({"currency_proof": proof} if proof else {}),
    }


def calculate_difference(request, context, catalog, store, control, trace):
    entry = context.comparison
    origin = context.comparison_origin
    question = origin.question if origin else request.question
    basis = entry.basis
    target_years = explicit_fiscal_years(question) - {basis.base_fiscal_year}
    metrics = metric_keys(basis.metric)
    raw = QUOTED.sub("", question)
    if (
        not AMOUNT_DIFFERENCE.search(question)
        or COMPLEX_DIFFERENCE.search(question + "\n" + request.question)
        or len(target_years) != 1 or len(metrics) != 1 or basis.presentation != "reported"
        or catalog.mentions(raw) - {basis.ticker} or metric_keys(raw) - metrics
        or key(basis.business_scope) not in {"consolidated", "company-wide", "合并", "公司合并", "合并报表"}
        or not entry.currency or entry.currency == "printed_dollar"
    ):
        return None
    scope = request.confirmed_context or {}
    year = next(iter(target_years))
    requested_reports = scope.get("report_years") or next((
        c["report_years"] for c in scope.get("companies") or [] if c["ticker"] == basis.ticker
    ), None)
    if scope.get("report_document_id") or (requested_reports and year not in requested_reports):
        return None
    base = catalog.by_id.get(basis.source_document_id)
    targets = [
        doc for doc in catalog.by_company_year.get((basis.ticker, year), [])
        if doc.form == "10-K" and doc.filed_at <= str(request.as_of) and doc.sha256
    ]
    if (
        base is None or base.form != "10-K" or base.fiscal_year != basis.base_fiscal_year
        or len(targets) != 1 or base.id == targets[0].id
    ):
        return None
    current = targets[0]
    label, labels = STATEMENTS[next(iter(metrics))]
    with trace.stage("conversation_baseline_difference", {
        "documents": [base.id, current.id], "fiscal_years": [basis.base_fiscal_year, year],
    }) as span:
        pin = entry.source_pin
        control.before_sql()
        base_rows = store.block_payloads([source.block_id for source in pin.spans])
        target_rows = store.source_statement_blocks(current.id, STATEMENT_TITLES)
        evidence = []
        values = []
        scale_label = None
        for cite, doc, rows in (("E1", base, base_rows), ("E2", current, target_rows)):
            blocks = [Block.model_validate(row["payload"]) for row in rows]
            matched = list(titled_statement_values(blocks, doc, labels))
            if len(matched) != 1:
                span["outputs"] = {"decision": "annual_rows_unverified"}
                return None
            parts, (amount, scale, usd, _row) = matched[0]
            if cite == "E1" and [
                (b.id, b.start, b.end) for b in parts
            ] != [(s.block_id, s.start, s.end) for s in pin.spans]:
                span["outputs"] = {"decision": "saved_statement_span_changed"}
                return None
            currency, proof = statement_currency(doc, parts[-1], labels, scale, amount, usd)
            if key(currency) != key(entry.currency) or key(f"{currency} {SCALE[scale]}") != key(basis.unit):
                span["outputs"] = {"decision": "statement_units_not_comparable"}
                return None
            scale_label = f"{scale}美元" if currency == "USD" else f"{scale} {currency}"
            values.append(amount)
            evidence.append(statement_evidence(cite, doc, parts, proof))
        change = values[1] - values[0]
        if re.search(r"[\u3400-\u9fff]", question):
            comparison = (
                f"与基准持平，差额为 0 {scale_label}" if not change
                else f"比基准{'高' if change > 0 else '低'} **{abs(change):,f} {scale_label}**"
            )
            answer = (
                f"{basis.ticker} FY{year} {label}为 **{values[1]:,f} {scale_label}**[E2]，"
                f"FY{basis.base_fiscal_year} 基准为 **{values[0]:,f} {scale_label}**[E1]。"
                f"FY{year} {comparison}。"
            )
            if re.search(r"截止|截至|公开时间", question):
                answer += f"两份财报在 {request.as_of} 均已公开。"
        else:
            direction = "unchanged" if not change else f"{abs(change):,f} {basis.unit} {'higher' if change > 0 else 'lower'}"
            answer = (
                f"{basis.ticker} FY{year} {basis.metric} was {values[1]:,f} {basis.unit} [E2], "
                f"{direction} versus the FY{basis.base_fiscal_year} baseline of {values[0]:,f} {basis.unit} [E1]."
            )
        span["outputs"] = {
            "decision": "verified", "difference": str(change), "unit": basis.unit, "model_called": False,
        }
        return {
            "answer": answer, "source": "verified_saved_annual_difference",
            "report_document_ids": [base.id, current.id], "evidence": evidence,
            "intent": ResolvedIntent(
                question=question[:1600], tickers=[basis.ticker],
                fact_years=[basis.base_fiscal_year, year], metric=basis.metric, business_scope=basis.business_scope,
                unit=basis.unit, formula="target annual amount - saved annual amount",
                history_source_turn_ids=[origin.turn_id] if origin else [],
                comparison_source_turn_id=entry.confirmed_in_turn_id,
            ),
        }


def verified_write(request, turn, store, registry, action, authorization, name):
    def reject(reason, answer, *, unavailable=False):
        return TurnResult(
            outcome="insufficient_evidence" if unavailable else "clarification_required",
            answer=answer, reason=reason, route="unsupported" if unavailable else "clarify",
        ), {"decision": reason}

    catalog = store.catalog()
    scope = request.confirmed_context or {}
    # A durable write is tied to a company and annual value explicitly present in the request.
    issuers = catalog.mentions(QUOTED.sub("", authorization))
    years = explicit_fiscal_years(authorization)
    metrics = metric_keys(QUOTED.sub("", authorization))
    if (
        len(issuers) != 1 or len(years) != 1 or len(metrics) != 1
        or not CONSOLIDATED.search(authorization) or OTHER_BASIS.search(authorization)
    ):
        return reject("baseline_write_scope_unverified", "请确认公司、合并报表指标和基准财年。")
    ticker, year, metric = next(iter(issuers)), next(iter(years)), next(iter(metrics))
    confirmed = {row["ticker"]: row["report_years"] for row in scope.get("companies") or []}
    if scope.get("ticker"):
        confirmed[scope["ticker"]] = scope.get("report_years")
    report_years = confirmed.get(ticker) if confirmed else scope.get("report_years")
    docs = [
        doc for doc in catalog.by_company_year.get((ticker, year), [])
        if doc.filed_at <= str(request.as_of) and doc.form == "10-K" and doc.sha256
        and ticker not in scope.get("excluded_tickers", [])
        and (not confirmed or ticker in confirmed)
        and (not report_years or year in report_years)
        and (not scope.get("report_document_id") or scope["report_document_id"] == doc.id)
    ]
    if len(docs) != 1:
        return reject("baseline_filing_not_unique", "当前范围内没有唯一可用的原始 10-K。", unavailable=True)
    doc = docs[0]
    display_metric, labels = STATEMENTS[metric]
    parts_and_values = list(titled_statement_values(
        [Block.model_validate(row["payload"]) for row in store.source_statement_blocks(doc.id, STATEMENT_TITLES)],
        doc, labels,
    ))
    publication = store.publication(doc.id)
    if len(parts_and_values) != 1 or not publication:
        return reject("baseline_statement_not_verified", "无法复核基准对应的原始报表行和单位。", unavailable=True)

    parts, (value, scale, usd, _row) = parts_and_values[0]
    currency, proof = statement_currency(doc, parts[-1], labels, scale, value, usd)
    unit = f"{currency} {SCALE[scale]}" if currency != "printed_dollar" else f"{SCALE[scale]} as printed ($)"
    basis = ComparisonBasis(
        ticker=ticker, base_fiscal_year=year, metric=metric.replace("_", " "),
        business_scope="consolidated",
        presentation="reported", source_document_id=doc.id, unit=unit,
    )
    pin = PresentationCitation(
        document_id=doc.id, document_hash=doc.sha256, publication_id=publication["signature"],
        chunk_id=parts[-1].id, spans=[PresentationSpan(block_id=b.id, start=b.start, end=b.end) for b in parts],
    )
    scope_id = scope_key(basis, currency)
    default = registry.defaults.get(scope_id)
    ident = "baseline-" + digest(turn.id)[:24]
    entry = SavedBaseline(
        id=ident, name=name, basis=basis, currency=currency, source_pin=pin, confirmed_in_turn_id=turn.id,
    )
    if action == "save_default" and default:
        return reject("baseline_replacement_required", "这个口径已有默认基准。请确认是否要长期替换。")
    if action == "replace_default" and not default:
        return reject("baseline_default_missing", "未找到同口径的默认基准，请确认是新建还是替换。")
    if name and any(
        scope_key(old.basis, old.currency) == scope_id and key(old.name) == key(name)
        for old in registry.entries.values()
    ):
        return reject("baseline_name_exists", "这个口径已有同名基准，请给新基准换个名称。")
    mutation = BaselineMutation(
        action=action, authorization=authorization, entry=entry,
        target_id=default if action == "replace_default" else None,
    )
    if not authorized_write(mutation, turn.input.raw_message):
        return reject("baseline_write_not_confirmed", "请确认是否要长期保存这个基准。")
    if len(registry.entries) >= 64:
        return reject("baseline_registry_full", "当前会话已达到基准数量上限。")

    refs = [
        EvidenceRef(
            id=f"reported-{i}", source_turn_id=turn.id, document_id=doc.id,
            accession=doc.accession, document_hash=doc.sha256, publication_id=pin.publication_id,
            filed_at=doc.filed_at, block_id=b.id, start=b.start, end=b.end, report_fy=doc.fiscal_year,
            actual_period=f"FY{year}", unit=unit, currency=currency, basis="reported",
            validation_version="titled-consolidated-statement-v1", quote_hash=digest(b.text),
        )
        for i, b in enumerate(parts, 1)
    ]
    evidence = [statement_evidence("E1", doc, parts, proof)]
    names = {"USD": "美元", "printed_dollar": "（原表以 $ 列示）"}
    amount_unit = f"{scale}{names.get(currency, ' ' + currency)}"
    label = f"「{name}」" if name else "该口径的默认基准"
    answer = f"已保存{label}。{ticker} FY{year} {display_metric}为 **{value:,f} {amount_unit}**[E1]。"
    return TurnResult(
        outcome="answered", answer=answer, reason="baseline_saved", route="reuse_evidence",
        resolved_intent=ResolvedIntent(
            question=request.question[:1600], tickers=[ticker], fact_years=[year],
            metric=basis.metric, business_scope=basis.business_scope, unit=unit,
        ),
        report_document_ids=[doc.id], evidence=refs, layered_memory=True, baseline_mutation=mutation,
        disclosure_as_of=request.as_of, pending_action="clear",
    ), {"decision": action, "baseline_id": ident, "evidence": evidence}
