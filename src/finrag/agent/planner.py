"""Metadata-driven query planning. No fixed issuer universe or financial synonym glossary."""

import json
import re
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, field_validator

from finrag.agent.scope import EXCLUDE, FilingPreference, report_year_constraints
from finrag.core.files import atomic_json, digest, read_jsonl
from finrag.core.models import Filing
from finrag.ingestion.chunk import token_count


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConfirmedCompany(Contract):
    ticker: str = Field(min_length=1, max_length=32)
    report_years: list[int] = Field(min_length=1, max_length=20)


class ConfirmedContext(Contract):
    ticker: str | None = None
    report_document_id: str | None = None
    report_years: list[int] | None = Field(default=None, min_length=1, max_length=20)
    companies: list[ConfirmedCompany] | None = Field(default=None, min_length=1, max_length=12)
    excluded_tickers: list[str] = Field(default_factory=list, max_length=12)
    as_of: date | None = None
    date_precision: Literal["day"] | None = None
    exclude_later_filings: bool = True


class Request(Contract):
    # Internal handoff only. The public request schema and model payload cannot set it.
    _source_documents: frozenset[str] | None = PrivateAttr(default=None)

    _filing_preferences: tuple[FilingPreference, ...] = PrivateAttr(default=())
    _research_focus: dict[str, str] = PrivateAttr(default_factory=dict)

    _research_metric: str | None = PrivateAttr(default=None)

    _verified_history: tuple[tuple[str, str], ...] = PrivateAttr(default=())

    _checked_plan: str | None = PrivateAttr(default=None)

    def handoff_digest(self, catalog, plan, config):
        """Only identical worker inputs may reuse the Supervisor's semantic validation."""
        docs = []
        for key in sorted(self._source_documents or ()):
            doc = catalog.by_id.get(key)
            if not doc or doc.filed_at > str(self.as_of) or doc.form != "10-K":
                raise PlanRejected("invalid_handoff_document")
            docs.append((key, doc.ticker, doc.fiscal_year, doc.accession, doc.sha256, doc.filed_at))
        if not docs or {(d[1], d[2]) for d in docs} != {
            (c.ticker, year) for c in plan.companies for year in c.report_years
        }:
            raise PlanRejected("invalid_handoff_scope")
        return digest(json.dumps([self.model_dump_json(), plan.model_dump_json(),
                                  config.model_dump_json(), docs, self._verified_history]))

    def with_checked_plan(self, catalog, plan, config):
        scoped = self.model_copy()
        scoped.history_provenance(catalog, plan)
        scoped._checked_plan = self.handoff_digest(catalog, plan, config)
        return scoped

    def check_handoff(self, catalog, plan, config):
        if self._checked_plan is None:
            return False
        if self._checked_plan != self.handoff_digest(catalog, plan, config):
            raise PlanRejected("changed_worker_handoff")
        return True

    def with_verified_history(self, pins):
        scoped = self.model_copy()
        scoped._verified_history = tuple(pins)
        return scoped

    def history_provenance(self, catalog, plan):
        """Revalidate Supervisor-bound source pins against the worker's current catalog."""
        if not self._verified_history:
            return ""
        issuers = set()
        selected = {(c.ticker, year) for c in plan.companies for year in c.report_years}
        for key, expected_hash in self._verified_history:
            doc = catalog.by_id.get(key)
            if (not doc or key not in (self._source_documents or ()) or doc.sha256 != expected_hash
                    or doc.form != "10-K" or doc.filed_at > str(min(self.as_of, plan.as_of))
                    or (doc.ticker, doc.fiscal_year) not in selected):
                raise PlanRejected("unverified_history_pin")
            issuers.add(doc.ticker)
        return " ".join(sorted(issuers))

    def with_research_focus(self, focus, *, metric=None):
        scoped = self.model_copy()
        scoped._research_focus = dict(focus)
        scoped._research_metric = metric if "drivers" in focus.values() else None
        return scoped

    def with_filings(self, preferences):
        scoped = self.model_copy()
        scoped._filing_preferences = tuple(preferences)
        return scoped

    def within_documents(self, ids):
        scoped = self.model_copy()
        documents = frozenset(ids)
        scoped._source_documents = documents if self._source_documents is None else self._source_documents & documents
        return scoped

    question: str = Field(min_length=1, max_length=16000)
    reading_context: str = Field(default="", max_length=24000)
    confirmed_context: dict | None = None
    as_of: date

    @field_validator("question")
    @classmethod
    def nonblank_question(cls, value):
        if not value.strip():
            raise ValueError("question_must_not_be_blank")
        return value

    @field_validator("confirmed_context")
    @classmethod
    def typed_confirmation(cls, value):
        if value is None:
            return None
        return ConfirmedContext(**value).model_dump(mode="json", exclude_unset=True)


class CompanyScope(Contract):
    ticker: str
    source_mention: str = Field(min_length=1)
    report_years: list[int] = Field(min_length=1, max_length=20)


class Need(Contract):
    id: str
    description: str = Field(min_length=1, max_length=700)
    source_quote: str = Field(min_length=1, max_length=700)


class Task(Contract):
    id: str
    need_ids: list[str] = Field(min_length=1, max_length=16)
    tickers: list[str] = Field(min_length=1, max_length=12)
    dense_queries: list[str] = Field(min_length=1, max_length=2)
    keywords: list[str] = Field(min_length=1, max_length=10)
    depends_on: list[str] = Field(default_factory=list)
    route: Literal["retrieve"] = "retrieve"


class TemporalScope(Contract):
    analysis_period: str = Field(min_length=1, max_length=700)
    source: Literal[
        "user_question", "reading_context", "confirmed_context", "catalog_default", "clarification"
    ]
    source_quote: str = Field(default="", max_length=700)
    rationale: str = Field(min_length=1, max_length=700)


class Plan(Contract):
    action: Literal["retrieve", "clarify", "insufficient_evidence"]
    as_of: date
    companies: list[CompanyScope] = Field(max_length=12)
    excluded_tickers: list[str] = Field(default_factory=list)
    period_basis: Literal["report_fy", "fact_fy", "mixed"]
    needs: list[Need] = Field(max_length=16)
    tasks: list[Task] = Field(max_length=4)
    clarification_questions: list[str] = Field(default_factory=list)
    unavailable_entities: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    period_interpretation: str
    # Older saved plans remain readable; new planner responses must supply this annotation.
    temporal_scope: TemporalScope | None = None


class PipelineConfig(Contract):
    index_name: str = "structure_512_table_context"
    max_tasks: int = Field(default=4, ge=1, le=4)
    max_variants: int = Field(default=2, ge=1, le=2)
    dense_k: int = Field(default=20, ge=1, le=50)
    fts_k: int = Field(default=20, ge=1, le=50)
    max_groups_per_task: int = Field(default=12, ge=1, le=30)
    max_search_calls: int = Field(default=192, ge=1, le=256)
    max_unique_candidates: int = Field(default=512, ge=1, le=1024)
    max_catalog_tokens: int = Field(default=6000, ge=500, le=20000)
    compact_planner_payload: bool = False
    context_candidate_limit: int = Field(default=80, ge=10, le=512)
    context_k: int = Field(default=10, ge=1, le=30)
    context_tokens: int = Field(default=8000, ge=1000, le=16000)
    source_cache_blocks: int = Field(default=1000, ge=1, le=10000)
    source_cache_characters: int = Field(default=2000000, ge=1000, le=20000000)
    max_table_tokens: int = Field(default=1200, ge=0, le=3000)
    rrf_c: int = Field(default=60, ge=1)
    dense_weight: float = Field(default=1.0, ge=0, le=2)
    fts_weight: float = Field(default=0.35, ge=0, le=2)
    collect_fts_for_ablation: bool = False
    context_strategy: Literal["rank", "coverage", "need_budget"] = "coverage"
    need_cost_exponent: float = Field(default=0.5, ge=0, le=1)
    expand_tables: bool = True
    task_coverage_bonus: float = Field(default=0.12, ge=0, le=1)
    period_coverage_bonus: float = Field(default=0.035, ge=0, le=1)
    coverage_rank_depth: int = Field(default=5, ge=1, le=30)
    overlap_threshold: float = Field(default=0.90, ge=0, le=1)


class PlanRejected(ValueError):
    data_rejection: str | None = None


class PlanCacheMiss(LookupError):
    pass


class Catalog:
    def __init__(self, filings, companies=None, *, segment_labels=None):
        self.filings = list(filings)
        self.by_id = {f.id: f for f in self.filings}
        self.by_company_year = {}
        self._segment_sources = {}
        self._eligible_segments = {}
        segment_labels = segment_labels or {}
        for f in self.filings:
            self.by_company_year.setdefault((f.ticker, f.fiscal_year), []).append(f)
            for name in segment_labels.get(f.id, {}):
                _, documents = self._segment_sources.setdefault(name.casefold(), (name, []))
                documents.append(f)
        registered = {c["ticker"].upper(): c for c in (companies or [])}
        self.companies = {}
        for f in self.filings:
            row = registered.get(f.ticker, {})
            self.companies.setdefault(
                f.ticker,
                {
                    "ticker": f.ticker,
                    "cik": f.cik,
                    "name": row.get("name", f.ticker),
                    "aliases": row.get("aliases", []),
                    "reports": [],
                },
            )["reports"].append(
                {
                    "id": f.id,
                    "report_fy": f.fiscal_year,
                    "period_end": f.period_end,
                    "filed_at": f.filed_at,
                    "form": f.form,
                    "amends": f.amends_document_id,
                }
            )

    @classmethod
    def load(cls, root):
        filings = [Filing(**r) for r in read_jsonl(root / "data/sources.jsonl")]
        registry_path = root / "configs/companies.json"
        registry = (
            read_jsonl(registry_path)
            if registry_path.suffix == ".jsonl"
            else (json.loads(registry_path.read_text()) if registry_path.exists() else [])
        )
        known = {r["ticker"]: r for r in registry}
        # SEC names can be discovered from metadata without adding aliases to Python code.
        for f in filings:
            p = root / "data/raw" / f"{f.ticker}_submissions.json"
            if p.exists() and f.ticker not in known:
                data = json.loads(p.read_text())
                known[f.ticker] = {"ticker": f.ticker, "name": data.get("name", f.ticker)}
        return cls(filings, list(known.values()))

    def metadata(self, as_of):
        names = {}
        for name, filings in self._business_sources(as_of):
            names.setdefault(filings[0].ticker, {})[name] = [f.id for f in filings]
        return [
            {
                **{k: v for k, v in row.items() if k != "reports"},
                "reports": [f for f in row["reports"] if f["filed_at"] <= str(as_of)],
                **({"business_references": names[row["ticker"]]} if row["ticker"] in names else {}),
            }
            for row in self.companies.values()
        ]

    def _business_sources(self, as_of):
        if not self._segment_sources:
            return []
        cutoff = str(as_of)
        if cutoff not in self._eligible_segments:
            result = []
            legal_names = {
                name.casefold()
                for ticker, row in self.companies.items()
                for name in [ticker, row["name"], *row["aliases"]]
                if name
            }
            for name, documents in self._segment_sources.values():
                eligible = [f for f in documents if f.filed_at <= cutoff]
                owners = {f.ticker for f in eligible}
                if (
                    name.casefold() not in legal_names
                    and len(owners) == 1
                    and self.mentions(name) <= owners
                ):
                    result.append((name, eligible))
            self._eligible_segments[cutoff] = result
        return self._eligible_segments[cutoff]

    def _business_matches(self, text, as_of):
        for name, filings in self._business_sources(as_of):
            for match in re.finditer(
                rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", text, re.IGNORECASE
            ):
                yield match, filings[0].ticker

    def business_mentions(self, text, as_of, *, include_excluded=False):
        """Return exact business phrases and their unique eligible issuers."""
        return {
            match.group(): ticker
            for match, ticker in self._business_matches(text, as_of)
            if include_excluded or not EXCLUDE.search(text[:match.start()])
        }

    def issuer_text(self, text, as_of):
        """Mask business names when detecting explicit legal-issuer mentions."""
        matches = list(self._business_matches(text, as_of))
        if not matches:
            return text
        masked = list(text)
        for match, _ in matches:
            masked[match.start() : match.end()] = " " * len(match.group())
        return "".join(masked)

    def mentions(self, text):
        found = set()
        for ticker, c in self.companies.items():
            for alias in [ticker, c["name"], *c["aliases"]]:
                if not alias:
                    continue
                boundary = rf"(?<![A-Za-z0-9_]){re.escape(alias)}(?![A-Za-z0-9_])"
                if re.search(boundary, text, re.IGNORECASE):
                    found.add(ticker)
        return found

    def explicit_exclusions(self, text, as_of=None):
        excluded = set()
        business_starts = {}
        if as_of is not None:
            for match, _ in self._business_matches(text, as_of):
                business_starts[match.start()] = max(match.end(), business_starts.get(match.start(), 0))
        for ticker, c in self.companies.items():
            for alias in [ticker, c["name"], *c["aliases"]]:
                matches = re.finditer(
                    r"(?:不要|排除|不含|不包括|excluding\s+|exclude\s+|except\s+)\s*("
                    + re.escape(alias)
                    + r")(?![A-Za-z0-9_])",
                    text,
                    re.IGNORECASE,
                )
                if any(m.end(1) > business_starts.get(m.start(1), -1) for m in matches):
                    excluded.add(ticker)
        return excluded

    def documents(self, scope, as_of):
        base = [
            f
            for year in scope.report_years
            for f in self.by_company_year.get((scope.ticker, year), [])
            if f.filed_at <= str(as_of)
        ]
        return sorted(f.id for f in base)


PLANNER_VERSION = "catalog-queryplan-v4-temporal-scope"
BUSINESS_SCOPE_GUIDANCE = """
catalog 中的 business_references 是在本轮截止日前已披露的业务分部名称和来源报告。用户要求查询其中某个确切名称时，可用原问或允许的历史中逐字的名称作为 source_mention，ticker 取所属发行人。保留实际业务范围。只问分部时不要查公司合并指标，也不要把业务分部名当作另一家上市公司。排除一个分部并不排除发行人其他业务。含糊或未验证的业务名先澄清。
已明确分部和可沿用的比较期间，只问该分部利润率时先核对分部披露。如果仅能用同口径的分部经营利润除以分部收入作答，标明这是经营利润率。如果多种口径均有披露且选择会改变结论，再澄清。
"""
FILING_RULES = """你是SEC财报检索规划器，输出json；不回答财务问题，不编造数字或SQL。
根据原问、用户阅读背景、已确认约束和语料catalog规划。catalog仅说明可用报告，不代表用户要查全部公司。
公司通过名称/别名/上下文映射至catalog ticker；中文与英文公司标识连写也有效，不要求空格。
不在catalog的公司放unavailable_entities，不替换成别家公司。需要比较且一方缺材料，可检索已知部分并说明限制。
公司、报告财年、实际事实期间、截止日、否定/排除条件不可被改写丢失。excluded_tickers仅列用户明确排除的公司，不能把所有未请求的catalog公司放进去。source_mention和source_quote必须逐字来自原问或阅读背景或确认上下文。
已确认的公司/报告/as_of必须保留。report_years决定查哪些报告，不等于事实财年；较新报告可以含更早的比较数据。
source_mention必须是catalog中该公司的名称/别名且逐字来自输入，或是用户已确认的report_document_id；不得借用别家名称或普通词充当实体依据。未登记/无法唯一映射的名称先澄清，不依据常识扩展公司范围。显式跨公司不同FY分别保留；confirmed_context.companies逐公司固定report_years。
阅读背景中明确'三个财年'且catalog恰有三份可用年度报告，可按该覆盖范围列明各公司报告财年；不能把库内最新当外部最新。
分析期间与信息截止日as_of独立：as_of只限制可用报告的公开日，不是所问业绩年份。今天为截止日时仍可问历史事实；较新且已公开的报告可以提供早期比较列。只有用户限定特定报告时才固定那些报告。
必须输出temporal_scope={analysis_period,source,source_quote,rationale}。analysis_period明确事实期间/期间歧义，不能只写截止日；rationale用一句简短可核对的选择依据，不输出思维过程。
source只能是user_question、reading_context、confirmed_context、catalog_default、clarification。前三者的source_quote必须逐字来自对应输入；catalog_default/clarification的source_quote留空。
用户明确给出财年、自然年、相对时间或已确认期间时保留原约束，不能改成默认全库范围。自然年与财年不能混用；仅说2024年且不同解释明显影响数字时，action=clarify、source=clarification，具体询问自然年还是公司财年。已明确FY/财年时不要多问。
未指定分析期间不是自动澄清理由。产品/业务介绍、可按库内覆盖解释的历年趋势等，合理使用所请求公司在截止日前已入库的全部报告年份，source=catalog_default，analysis_period说明按各公司现有报告覆盖期间回答，limitations明确这些实际年份及覆盖不代表完整历史或库外最新资料。
比较时不同公司的同名FY不等于相同实际起止日，应保留实际期间并说明可比性；若比较必须对齐的时间/基准缺失且会改变答案，具体澄清，不能静默取最新年或共同交集。澄清时tasks为空，不执行检索/生成。部分市场份额等需额外澄清不必阻止其余可回答部分。
'目前市场份额'等缺时间/市场口径时先回答可支持的产品关系，limitations列出其余需澄清/外部材料的部分，不整题拒绝。
无公司或无明确取证目标且无法从已确认上下文恢复时action=clarify，列具体问题。不因英文ticker连写中文而澄清。
"""
SEARCH_TASK_RULES = """最多4个retrieve任务，每任务最多2条英文dense_queries（独立完整描述取证目标）；中文概念翻译而不是固定同义词替换。
每任务keywords是3–8个具体英文检索词组，如指标/产品/风险术语，不要公司名/财年/Item编号/目录等元数据词来匹配正文。
相关信息需求可合为一个任务，need_ids映射所有需求；跨年比较任务通常包含同一公司的全部已选财年。
"""
PLANNER_PROMPT = (
    FILING_RULES
    + "截止日、公司范围等执行约束放入对应字段，不创建无取证任务的need；每个need必须被tasks.need_ids覆盖。所有可回答/需要披露缺项的信息需求分配need ID，确保原问所有子问都有need，不能只保留第一个指标。\n"
    + SEARCH_TASK_RULES
    + """只支持retrieve，depends_on通常为空；计算/季度/预测工具未开放，limitations说明缺能力，但仍检索支持事实/公式的原文。
参数之外不得增加字段。action非retrieve时tasks为空；retrieve时companies/needs/tasks均非空。
JSON结构示例（值仅作格式示意，不能当本题实体）：
{"action":"retrieve","as_of":"2020-01-01","companies":[{"ticker":"EXAMPLE","source_mention":"Example","report_years":[2019]}],
"excluded_tickers":[],"period_basis":"mixed","needs":[{"id":"n1","description":"Revenue trend and disclosed growth drivers","source_quote":"收入变化"}],
"tasks":[{"id":"t1","need_ids":["n1"],"tickers":["EXAMPLE"],"dense_queries":["Revenue and year-over-year growth, management explanation"],
"keywords":["revenue","growth drivers"],"depends_on":[],"route":"retrieve"}],
"clarification_questions":[],"unavailable_entities":[],"limitations":[],"period_interpretation":"User-provided report FY; actual value periods must be checked in tables",
"temporal_scope":{"analysis_period":"Requested fiscal year","source":"user_question","source_quote":"exact period words from the question","rationale":"The question explicitly specifies a fiscal period; check actual dates in evidence"}}
"""
)


def validate_plan(
    plan,
    request,
    catalog,
    config,
    *,
    require_temporal_scope=False,
    inherited_provenance="",
    retained_scopes=(),
):
    request_text = request.question + "\n" + request.reading_context
    explicit_text = (
        request_text + "\n" + json.dumps(request.confirmed_context or {}, ensure_ascii=False)
    )
    text = explicit_text + ("\n" + inherited_provenance if inherited_provenance else "")
    if plan.as_of > request.as_of or (
        plan.as_of < request.as_of and str(plan.as_of) not in explicit_text
    ):
        raise PlanRejected("cutoff_changed_without_user_evidence")
    selected = {s.ticker for s in plan.companies}
    excluded = set(plan.excluded_tickers)
    covered_companies = selected | {scope.ticker for scope in retained_scopes}
    years_by_company = {}
    for scope in [*plan.companies, *retained_scopes]:
        years_by_company.setdefault(scope.ticker, set()).update(scope.report_years)
    confirmed = request.confirmed_context or {}
    company_rows = confirmed.get("companies") or []
    confirmed_companies = {r["ticker"]: set(r["report_years"]) for r in company_rows}
    if len(confirmed_companies) != len(company_rows):
        raise PlanRejected("duplicate_confirmed_company")
    if confirmed.get("ticker"):
        confirmed_companies.setdefault(
            confirmed["ticker"], set(confirmed.get("report_years") or [])
        )
    confirmed_exclusions = set(confirmed.get("excluded_tickers", []))
    named_issuer_text = catalog.issuer_text(explicit_text, plan.as_of)
    explicit_issuers = catalog.mentions(named_issuer_text)
    if excluded - explicit_issuers - confirmed_exclusions:
        raise PlanRejected("unsupported_exclusion")
    if len(selected) != len(plan.companies) or covered_companies & excluded:
        raise PlanRejected("duplicate_or_excluded_company")
    if selected - set(catalog.companies) and plan.action == "retrieve":
        raise PlanRejected("unknown_company_selected")
    explicit_exclusions = catalog.explicit_exclusions(explicit_text, plan.as_of)
    if explicit_exclusions - excluded:
        raise PlanRejected("explicit_exclusion_lost")
    # Non-retrieval outcomes can explicitly explain unresolved companies.
    if explicit_issuers - covered_companies - excluded and plan.action == "retrieve":
        raise PlanRejected("explicit_company_lost")
    if plan.action == "retrieve" and (
        set(catalog.business_mentions(request.question, plan.as_of).values()) - covered_companies
    ):
        raise PlanRejected("explicit_business_issuer_lost")
    businesses = catalog.business_mentions(text, plan.as_of) if plan.action == "retrieve" else {}
    source_issuer_text = catalog.issuer_text(text, plan.as_of)
    mentioned_issuers = catalog.mentions(source_issuer_text)
    unsupported = (
        covered_companies - mentioned_issuers - set(businesses.values()) - set(confirmed_companies)
    )
    if plan.action == "retrieve" and unsupported:
        document = catalog.by_id.get(confirmed.get("report_document_id"))
        if document is None or unsupported != {document.ticker}:
            raise PlanRejected("unrequested_company_selected")
    if (
        confirmed_companies
        and plan.action == "retrieve"
        and covered_companies != set(confirmed_companies)
    ):
        raise PlanRejected("confirmed_company_scope_changed")
    if confirmed_exclusions - excluded:
        raise PlanRejected("confirmed_exclusion_lost")
    for scope in [*plan.companies, *retained_scopes]:
        if scope.source_mention not in text:
            raise PlanRejected("company_mention_not_in_request")
        if plan.action == "retrieve":
            matched = catalog.mentions(scope.source_mention)
            document = catalog.by_id.get(confirmed.get("report_document_id"))
            opaque_confirmation = (
                document is not None
                and document.ticker == scope.ticker
                and scope.source_mention == document.id
            )
            business_binding = businesses.get(scope.source_mention) == scope.ticker
            issuer_binding = matched == {scope.ticker} and scope.source_mention in source_issuer_text
            if not issuer_binding and not opaque_confirmation and not business_binding:
                raise PlanRejected("company_mention_alias_mismatch")
            fixed_years = confirmed_companies.get(scope.ticker)
            if fixed_years and years_by_company[scope.ticker] != fixed_years:
                raise PlanRejected("confirmed_report_year_changed")
        available = {
            f.fiscal_year
            for f in catalog.filings
            if f.ticker == scope.ticker and f.filed_at <= str(plan.as_of)
        }
        if set(scope.report_years) - available and plan.action == "retrieve":
            raise PlanRejected("report_year_not_available")
    if confirmed.get("as_of") and str(plan.as_of) != confirmed["as_of"]:
        raise PlanRejected("confirmed_cutoff_changed")
    if confirmed.get("report_document_id"):
        filing = next((f for f in catalog.filings if f.id == confirmed["report_document_id"]), None)
        if filing is None or covered_companies != {filing.ticker}:
            raise PlanRejected("confirmed_report_scope_changed")
        if years_by_company[filing.ticker] != {filing.fiscal_year}:
            raise PlanRejected("confirmed_report_year_changed")
    report_syntax = re.search(
        r"年报|年度报告|\b(?:10-K|annual\s+reports?|reports?)\b",
        request_text,
        re.IGNORECASE,
    )
    if plan.action == "retrieve" and (plan.period_basis != "fact_fy" or report_syntax):
        try:
            issuer_aliases = catalog.companies.copy()
            for phrase, ticker in catalog.business_mentions(request_text, plan.as_of).items():
                row = issuer_aliases[ticker]
                issuer_aliases[ticker] = {**row, "aliases": [*row["aliases"], phrase]}
            required, excluded_years = report_year_constraints(request_text, issuer_aliases, planned=years_by_company)
        except ValueError as exc:
            raise PlanRejected(str(exc)) from None
        for ticker, years in years_by_company.items():
            if years & excluded_years.get(ticker, set()):
                raise PlanRejected("explicit_report_year_exclusion_lost")
            wanted = required.get(ticker, set()) - excluded_years.get(ticker, set())
            if not wanted.issubset(years):
                raise PlanRejected("explicit_report_year_lost")
    need_ids, task_ids = {n.id for n in plan.needs}, {t.id for t in plan.tasks}
    if len(need_ids) != len(plan.needs) or len(task_ids) != len(plan.tasks):
        raise PlanRejected("duplicate_need_or_task")
    for need in plan.needs:
        if need.source_quote not in text:
            raise PlanRejected("need_quote_not_in_request")
    covered = set()
    for task in plan.tasks:
        if set(task.tickers) - selected or set(task.need_ids) - need_ids:
            raise PlanRejected("invalid_task_scope_or_needs")
        if set(task.depends_on) - task_ids or task.id in task.depends_on:
            raise PlanRejected("invalid_dependencies")
        if len(task.dense_queries) > config.max_variants:
            raise PlanRejected("variant_limit")
        if any(not q.strip() or len(q) > 1200 for q in task.dense_queries + task.keywords):
            raise PlanRejected("query_size_limit")
        covered.update(task.need_ids)

    def visit(key, seen):
        if key in seen:
            raise PlanRejected("dependency_cycle")
        for dep in next(t for t in plan.tasks if t.id == key).depends_on:
            visit(dep, seen | {key})

    for key in task_ids:
        visit(key, set())
    if len(plan.tasks) > config.max_tasks:
        raise PlanRejected("task_limit")
    if plan.action == "retrieve" and (
        not selected or not need_ids or not task_ids or covered != need_ids
    ):
        raise PlanRejected("incomplete_retrieval_plan")
    if plan.action == "retrieve" and {t for task in plan.tasks for t in task.tickers} != selected:
        raise PlanRejected("selected_company_without_task")
    if plan.action != "retrieve" and plan.tasks:
        raise PlanRejected("nonretrieval_tasks")
    if plan.action == "clarify" and not plan.clarification_questions:
        raise PlanRejected("missing_clarification_question")
    validate_temporal_scope(
        plan,
        request,
        catalog,
        required=require_temporal_scope,
        inherited_provenance=inherited_provenance,
    )
    return plan


def validate_temporal_scope(plan, request, catalog, *, required=False, inherited_provenance=""):
    scope = plan.temporal_scope
    if scope is None:
        if required:
            raise PlanRejected("missing_temporal_scope")
        return
    if not scope.analysis_period.strip() or not scope.rationale.strip():
        raise PlanRejected("empty_temporal_scope")
    sources = {
        "user_question": request.question,
        "reading_context": request.reading_context
        + ("\n" + inherited_provenance if inherited_provenance else ""),
        "confirmed_context": json.dumps(request.confirmed_context or {}, ensure_ascii=False),
    }
    if scope.source in sources:
        if not scope.source_quote.strip() or scope.source_quote not in sources[scope.source]:
            raise PlanRejected("temporal_scope_quote_not_in_source")
    elif scope.source_quote:
        raise PlanRejected("inferred_temporal_scope_has_user_quote")
    if scope.source == "clarification" and plan.action != "clarify":
        raise PlanRejected("unresolved_temporal_scope_cannot_retrieve")
    if scope.source != "catalog_default":
        return
    if plan.action != "retrieve":
        raise PlanRejected("catalog_default_requires_retrieval")
    confirmed = request.confirmed_context or {}
    if any(confirmed.get(k) for k in ("report_years", "report_document_id", "companies")):
        raise PlanRejected("confirmed_period_cannot_use_catalog_default")
    # Guard explicit year syntax; semantic/relative-period interpretation remains the planner's job.
    if re.search(
        r"(?<![A-Za-z0-9])(?:FY\s*)?(?:19|20)\d{2}(?![0-9])",
        request.question + request.reading_context,
    ):
        raise PlanRejected("explicit_period_cannot_use_catalog_default")
    for company in plan.companies:
        eligible = {
            f.fiscal_year
            for f in catalog.filings
            if f.ticker == company.ticker and f.filed_at <= str(plan.as_of)
        }
        if set(company.report_years) != eligible:
            raise PlanRejected("catalog_default_report_coverage_omitted")


def plan_request(request, catalog, config, llm, cache_dir):
    def check(plan):
        validate_plan(plan, request, catalog, config, require_temporal_scope=True)

    return _plan_with_contract(
        request,
        catalog,
        config,
        llm,
        cache_dir,
        response_type=Plan,
        check=check,
        version=PLANNER_VERSION,
        prompt=PLANNER_PROMPT,
    )


def _without_schema_titles(schema):
    if isinstance(schema, bool):
        return schema
    projected = {key: value for key, value in schema.items() if key != "title"}
    # Only traverse schema positions. A property named "title" and literal
    # values in default, examples and enum are part of the actual contract.
    for key in ("$defs", "properties", "patternProperties", "dependentSchemas"):
        if key in projected:
            projected[key] = {
                name: _without_schema_titles(value) for name, value in projected[key].items()
            }
    for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
        if key in projected:
            projected[key] = [_without_schema_titles(value) for value in projected[key]]
    for key in (
        "items", "contains", "additionalProperties", "propertyNames",
        "if", "then", "else", "not",
    ):
        if key in projected:
            projected[key] = _without_schema_titles(projected[key])
    return projected


def compact_planner_payload(payload):
    return json.dumps(
        {**payload, "response_contract": _without_schema_titles(payload["response_contract"])},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _plan_with_contract(
    request,
    catalog,
    config,
    llm,
    cache_dir,
    *,
    response_type,
    check,
    version,
    prompt,
    conversation=None,
    repair_guidance="",
    should_cache=None,
    purpose="query_planning",
    allow_repair=True,
    cache_only=False,
):
    text = (
        request.question
        + "\n"
        + request.reading_context
        + "\n"
        + json.dumps(request.confirmed_context or {}, ensure_ascii=False)
    )
    mentions = catalog.business_mentions(text, request.as_of, include_excluded=True)
    if not mentions and conversation and not catalog.mentions(text):
        history = json.dumps(conversation, ensure_ascii=False)
        mentions = catalog.business_mentions(history, request.as_of)
    relevant_names = {name.casefold() for name in mentions}
    metadata = catalog.metadata(request.as_of)
    for row in metadata:
        references = {
            name: documents
            for name, documents in row.pop("business_references", {}).items()
            if name.casefold() in relevant_names
        }
        if references:
            row["business_references"] = references
    if relevant_names:
        prompt += BUSINESS_SCOPE_GUIDANCE
        version += "-business-references"
    encoded = json.dumps(metadata, ensure_ascii=False)
    if token_count(encoded) > config.max_catalog_tokens:
        # Large catalogs: use explicit metadata aliases to narrow prompt input only.
        # Full catalog still validates exclusions/unknown entities and selected reports.
        mentioned = catalog.mentions(text) | set(mentions.values())
        if conversation is not None:
            history = json.dumps(conversation, ensure_ascii=False)
            mentioned.update(catalog.mentions(history))
        metadata = [r for r in metadata if r["ticker"] in mentioned]
        if (
            not metadata
            or token_count(json.dumps(metadata, ensure_ascii=False)) > config.max_catalog_tokens
        ):
            raise PlanRejected("catalog_capacity_exceeded_narrow_company_scope")
    response_contract = response_type.model_json_schema()
    research_contract = (
        response_contract if conversation is None else response_contract["$defs"]["Plan"]
    )
    research_contract["required"].append("temporal_scope")
    research_contract["properties"]["temporal_scope"] = {"$ref": "#/$defs/TemporalScope"}
    payload = {
        "request": request.model_dump(mode="json"),
        "catalog": metadata,
        "response_contract": response_contract,
        **({"conversation": conversation} if conversation is not None else {}),
    }
    if config.compact_planner_payload:
        version += "-compact-schema-v1"
        encoded_payload = compact_planner_payload(payload)
    else:
        encoded_payload = json.dumps(payload, ensure_ascii=False)
    messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": encoded_payload},
    ]
    key = digest(json.dumps([version, messages], ensure_ascii=False))
    path = Path(cache_dir) / f"{key}.json"
    parse_response = getattr(response_type, "parse_planner_reply", None)
    parsing = {}

    def parse(raw):
        parsing.clear()
        return parse_response(raw, parsing) if parse_response else response_type.model_validate_json(raw)

    cached = path.exists()
    if cached:
        result = json.loads(path.read_text())
        plan = parse(result["answer"])
        plan = check(plan) or plan
        return plan, {
            "cached": True,
            **parsing,
            "cache_key": key,
            "api_result": result,
            "messages": messages,
            "prompt_version": version,
            "repairs": 0,
        }
    if cache_only:
        raise PlanCacheMiss(key)
    repairs = 0
    for attempt in range(2):
        from finrag.agent.policy import check_control, claim_repair

        check_control()
        if attempt:
            claim_repair("planner")
        result = llm.generate(messages, max_tokens=4096, json_object=True, purpose=purpose)
        if result["finish_reason"] != "stop":
            raise PlanRejected("planner_response_truncated")
        try:
            try:
                plan = parse(result["answer"])
            except ValidationError as exc:
                # Field locations/types help the single repair; never echo input values.
                fields = [
                    {"field": ".".join(map(str, e["loc"])), "type": e["type"]}
                    for e in exc.errors(include_input=False, include_url=False)[:12]
                ]
                raise PlanRejected("planner_schema_invalid: " + json.dumps(fields)) from None
            plan = check(plan) or plan
        except PlanRejected as exc:
            if attempt == 1 or not allow_repair:
                raise
            repairs += 1
            messages = [
                *messages,
                {"role": "assistant", "content": result["answer"]},
                {
                    "role": "user",
                    "content": "上一份json未通过业务校验："
                    + str(exc)
                    + "。只修复该计划，不更改原问/已确认约束；每个need必须映射到任务；排除字段只放明确排除的公司。返回完整json。"
                    + repair_guidance,
                },
            ]
            continue
        if should_cache is None or should_cache(plan):
            atomic_json(path, result)
        return plan, {
            "cached": False,
            **parsing,
            "cache_key": key,
            "api_result": result,
            "messages": messages,
            "prompt_version": version,
            "repairs": repairs,
        }
    raise PlanRejected("planner_validation_failed")
