import json
from datetime import date
from decimal import Decimal

import pytest

from finrag.agent.planner import (
    Catalog,
    PipelineConfig,
    Plan,
    PlanRejected,
    Request,
    plan_request,
    validate_plan,
)
from finrag.answering.generation import generate_answer, validate_answer
from finrag.core.models import Block, Chunk, Filing, Hit
from finrag.retrieval.context import assemble, build_context
from finrag.retrieval.search import prepare_searches


def filing(ticker="ACME", year=2024, day="2024-02-20"):
    return Filing(
        id=f"{ticker}_FY{year}",
        ticker=ticker,
        cik=123,
        fiscal_year=year,
        form="10-K",
        accession=f"{ticker}{year}",
        period_end=f"{year}-01-28",
        filed_at=day,
        source_url="https://example.test/filing",
    )


def plan(tickers=("ACME",), **updates):
    data = {
        "action": "retrieve",
        "as_of": "2026-10-11",
        "companies": [{"ticker": t, "source_mention": t, "report_years": [2024]} for t in tickers],
        "excluded_tickers": [],
        "period_basis": "report_fy",
        "needs": [{"id": "n1", "description": "Revenue trend", "source_quote": "收入"}],
        "tasks": [
            {
                "id": "t1",
                "need_ids": ["n1"],
                "tickers": list(tickers),
                "dense_queries": ["Revenue and management explanation"],
                "keywords": ["revenue", "growth"],
                "depends_on": [],
                "route": "retrieve",
            }
        ],
        "clarification_questions": [],
        "unavailable_entities": [],
        "limitations": [],
        "period_interpretation": "User report FY",
    }
    data.update(updates)
    return Plan(**data)


def test_new_company_metadata_and_chinese_boundaries():
    catalog = Catalog([filing("ACME"), filing("OTHER")])
    assert catalog.mentions("比较ACME和OTHER的收入") == {"ACME", "OTHER"}
    assert not catalog.mentions("ACMEX没有这些数据")
    request = Request(question="比较ACME和OTHER的收入", as_of="2026-10-11")
    assert validate_plan(plan(("ACME", "OTHER")), request, catalog, PipelineConfig())
    with pytest.raises(PlanRejected, match="explicit_company_lost"):
        validate_plan(plan(), request, catalog, PipelineConfig())


def test_business_reference_is_cutoff_bound_and_requires_a_unique_issuer():
    acme, other = filing(), filing("OTHER", day="2024-03-01")
    catalog = Catalog([acme, other], segment_labels={acme.id: {"ACS"}, other.id: {"acs"}})
    request = Request(question="ACS的收入", as_of="2024-02-29")
    candidate = plan(as_of="2024-02-29")
    candidate.companies[0].source_mention = "ACS"
    assert validate_plan(candidate, request, catalog, PipelineConfig())
    assert catalog.metadata(request.as_of)[0]["business_references"] == {"ACS": [acme.id]}
    assert not catalog.business_mentions("ACSS的收入", request.as_of)
    assert not catalog.business_mentions("不要 ACS", request.as_of)

    for cutoff in ["2024-02-10", "2024-03-01"]:
        with pytest.raises(PlanRejected, match="unrequested_company_selected"):
            validate_plan(
                candidate.model_copy(update={"as_of": date.fromisoformat(cutoff)}),
                Request(question=request.question, as_of=cutoff),
                catalog,
                PipelineConfig(),
            )


def test_business_exclusions_do_not_change_issuer_exclusions():
    acme, other = filing(), filing("OTHER")
    catalog = Catalog(
        [acme, other],
        [{"ticker": "ACME", "name": "Acme Group", "aliases": ["Acme"]}],
        segment_labels={acme.id: {"Acme Cloud", "Acme Devices"}},
    )
    date = "2026-10-11"
    request = Request(question="OTHER收入，不要 Acme Cloud", as_of=date)
    assert validate_plan(plan(("OTHER",)), request, catalog, PipelineConfig())
    assert not catalog.explicit_exclusions(request.question, date)
    assert catalog.explicit_exclusions("OTHER收入，不要 Acme", date) == {"ACME"}
    with pytest.raises(PlanRejected, match="explicit_business_issuer_lost"):
        validate_plan(
            plan(("OTHER",)),
            Request(question="对比 OTHER 和 Acme Devices 的收入", as_of=date),
            catalog,
            PipelineConfig(),
        )
    wrong_name = plan()
    wrong_name.companies[0].source_mention = "Acme"
    with pytest.raises(PlanRejected, match="company_mention_alias_mismatch"):
        validate_plan(
            wrong_name, Request(question="Acme Cloud 的收入", as_of=date), catalog, PipelineConfig()
        )


def test_exclusions_and_confirmed_scope_cannot_be_lost():
    catalog = Catalog([filing(), filing("OTHER")])
    request = Request(question="ACME收入，不要OTHER", as_of="2026-10-11")
    with pytest.raises(PlanRejected, match="explicit_exclusion_lost"):
        validate_plan(plan(("ACME", "OTHER")), request, catalog, PipelineConfig())
    assert validate_plan(plan(excluded_tickers=["OTHER"]), request, catalog, PipelineConfig())
    request = Request(
        question="ACME收入",
        as_of="2024-02-20",
        confirmed_context={"report_document_id": "ACME_FY2024", "as_of": "2024-02-20"},
    )
    with pytest.raises(PlanRejected, match="cutoff_changed"):
        validate_plan(plan(), request, catalog, PipelineConfig())
    assert validate_plan(plan(as_of="2024-02-20"), request, catalog, PipelineConfig())


def test_explicit_period_unknown_scope_and_need_dependencies():
    catalog = Catalog([filing(), filing(year=2025)])
    request = Request(question="ACME FY2024收入", as_of="2026-10-11")
    wrong = plan()
    wrong.companies[0].report_years = [2025]
    with pytest.raises(PlanRejected, match="explicit_report_year_lost"):
        validate_plan(wrong, request, catalog, PipelineConfig())
    wrong = plan(("UNKNOWN",))
    with pytest.raises(PlanRejected, match="unknown_company_selected"):
        validate_plan(wrong, request, catalog, PipelineConfig())
    wrong = plan()
    wrong.tasks[0].depends_on = ["t1"]
    with pytest.raises(PlanRejected, match="invalid_dependencies"):
        validate_plan(wrong, request, catalog, PipelineConfig())
    wrong = plan()
    wrong.needs[0].source_quote = "NOT_IN_REQUEST"
    with pytest.raises(PlanRejected, match="need_quote"):
        validate_plan(wrong, request, catalog, PipelineConfig())


def test_scope_resource_preflight_and_historical_exclusion():
    catalog = Catalog([filing(), filing(year=2025)])
    p = plan(as_of="2024-02-20")
    assert {d for j in prepare_searches(p, catalog, PipelineConfig()) for d in j["documents"]} == {
        "ACME_FY2024"
    }
    with pytest.raises(PlanRejected, match="search_call_resource_limit"):
        prepare_searches(p, catalog, PipelineConfig(max_search_calls=1))


def test_planner_cache_schema_and_no_label_input(tmp_path):
    catalog = Catalog([filing()])
    request = Request(question="ACME收入", as_of="2026-10-11")

    class LLM:
        calls = 0

        def generate(self, messages, **kwargs):
            self.calls += 1
            assert "golden" not in json.dumps(messages)
            assert kwargs["json_object"] is True
            return {
                "answer": plan(
                    temporal_scope={
                        "analysis_period": "Available report coverage",
                        "source": "catalog_default",
                        "source_quote": "",
                        "rationale": "No period supplied; use all eligible reports",
                    }
                ).model_dump_json(),
                "finish_reason": "stop",
            }

    llm = LLM()
    assert plan_request(request, catalog, PipelineConfig(), llm, tmp_path)[1]["cached"] is False
    assert plan_request(request, catalog, PipelineConfig(), llm, tmp_path)[1]["cached"] is True
    assert llm.calls == 1

    class Bad:
        def generate(self, *args, **kwargs):
            return {"answer": '{"sql":"DROP TABLE"}', "finish_reason": "stop"}

    with pytest.raises(PlanRejected, match="schema_invalid"):
        plan_request(request, catalog, PipelineConfig(), Bad(), tmp_path / "new")


def test_same_source_table_expansion_is_budgeted_and_maps_real_spans():
    text = "Metric | 2024 | 2023\nRevenue | 100 | 80\nMargin | 20 | 10"
    b = Block(
        id="b",
        document_id="ACME_FY2024",
        ordinal=0,
        kind="table",
        section="Item 8",
        text=text,
        start=100,
        end=100 + len(text),
        locator={},
    )
    h = Hit(
        chunk=Chunk(
            id="c",
            document_id=b.document_id,
            index_id="ix",
            section="Item 8",
            text="Revenue | 100 | 80",
            embedding_text="Revenue | 100 | 80",
            tokens=8,
            spans=[{"block_id": "b", "start": 120, "end": 139}],
            block_ids=["b"],
        ),
        score=0.1,
        method="dense",
    )

    class Store:
        def blocks(self, ids):
            return {"b": b}

    cfg = PipelineConfig()
    expanded, rendered = assemble(h, Store(), filing(), cfg)
    assert text in rendered and expanded.expanded_spans == [
        {"block_id": "b", "start": 100, "end": 100 + len(text)}
    ]
    selected, texts, meta = build_context(
        [h], {"c": [{"task_id": "t1", "task_rank": 1}]}, Store(), [filing()], cfg
    )
    assert selected[0].expanded_spans and "Margin" in texts["c"]
    assert meta["context_proxy_tokens"] <= cfg.context_tokens
    plain, _ = assemble(h, Store(), filing(), cfg.model_copy(update={"expand_tables": False}))
    assert plain.expanded_spans == []


@pytest.mark.parametrize("with_limitations", [True, False])
def test_answer_validates_all_needs_and_citation_ids_without_gold(with_limitations):
    data = {
        "plan": plan().model_dump(mode="json"),
        "inputs": {
            "original_question": "ACME收入",
            "reading_context": "",
            "confirmed_context": None,
            "as_of": "2026-10-11",
        },
        "runtime_evidence": [{"citation": "E1", "text": "Revenue 100"}],
        "reference": "GOLD_CANARY",
    }

    class LLM:
        def generate(self, messages, **kwargs):
            assert "GOLD_CANARY" not in json.dumps(messages)
            return {
                "answer": json.dumps(
                    {
                        "sections": [
                            {
                                "need_id": "n1",
                                "status": "supported",
                                "answer": "收入100[E1]",
                                "citations": ["E1"],
                                "missing_evidence": [],
                            }
                        ],
                        **({"limitations": []} if with_limitations else {}),
                    }
                ),
                "finish_reason": "stop",
                "peak_list_cost_usd": str(Decimal(".001")),
            }

    structure = generate_answer(data, LLM())["structured_answer"]
    assert structure["sections"][0]["need_id"] == "n1"
    assert structure["limitations"] == []

    class Bad(LLM):
        def generate(self, *args, **kwargs):
            result = super().generate(*args, **kwargs)
            result["answer"] = result["answer"].replace("E1", "E99")
            return result

    with pytest.raises(PlanRejected, match="invalid_citation"):
        generate_answer(data, Bad())


def test_generation_only_scope_contract_preserves_required_evidence():
    data = {
        "plan": {"needs": [
            {"id": "n1", "description": "Requested cost change"},
            {"id": "n2", "description": "Unasked market outlook"},
        ]},
        "inputs": {
            "original_question": "Did costs go down?",
            "reading_context": "",
            "confirmed_context": None,
            "as_of": "2026-10-11",
        },
        "runtime_evidence": [{"citation": "E1", "text": "Costs fell from 8 to 6."}],
    }
    answer = {
        "sections": [{
            "need_id": "n1", "status": "partial", "answer": "Costs fell [E1].",
            "citations": ["E1"], "missing_evidence": ["Comparable unit costs"],
        }],
        "limitations": ["Reported total costs"],
        "omitted_needs": ["n2"],
    }

    def receipt():
        return {"answer": json.dumps(answer), "finish_reason": "stop"}

    class Model:
        def generate(self, messages, **kwargs):
            assert "omitted_needs" in messages[0]["content"]
            return receipt()

    result = generate_answer(data, Model(), scope_bound=True)
    assert "Costs fell [E1]" in result["answer"]
    assert "Comparable unit costs" in result["answer"]
    assert "Unasked market outlook" not in result["answer"]
    assert result["structured_answer"]["omitted_needs"] == ["n2"]
    assert result["prompt_version"].endswith("-scope-bound-v2")
    with pytest.raises(PlanRejected, match="answer_schema_invalid"):
        validate_answer(receipt(), data["plan"], data["runtime_evidence"])

    for omitted in (["n1", "n2"], ["n2", "n2"], ["n2", "other"]):
        answer["omitted_needs"] = omitted
        with pytest.raises(PlanRejected, match="answer_invalid_scope_omissions"):
            validate_answer(receipt(), data["plan"], data["runtime_evidence"], scope_bound=True)
    answer["omitted_needs"] = ["n2"]
    answer["sections"][0]["answer"] = "Costs fell [E9]."
    with pytest.raises(PlanRejected, match="answer_invalid_citation"):
        validate_answer(receipt(), data["plan"], data["runtime_evidence"], scope_bound=True)


def test_opaque_document_id_and_explicit_year_exclusion():
    catalog = Catalog([filing(), filing(year=2025)])
    request = Request(question="ACME FY2025收入，不要FY2024", as_of="2026-10-11")
    p = plan()
    p.companies[0].report_years = [2025]
    assert validate_plan(p, request, catalog, PipelineConfig())
    p.companies[0].report_years = [2024, 2025]
    with pytest.raises(PlanRejected, match="year_exclusion_lost"):
        validate_plan(p, request, catalog, PipelineConfig())


def test_unavailable_company_is_a_valid_nonretrieval_outcome():
    request = Request(question="UNKNOWN收入", as_of="2026-10-11")
    p = plan(
        ("UNKNOWN",), action="insufficient_evidence", tasks=[], unavailable_entities=["UNKNOWN"]
    )
    assert (
        validate_plan(p, request, Catalog([filing()]), PipelineConfig()).action
        == "insufficient_evidence"
    )


def test_dense_default_does_not_spend_fts_queries():
    p = plan()
    catalog = Catalog([filing()])
    jobs = prepare_searches(p, catalog, PipelineConfig(fts_weight=0))
    assert all(j["method"] == "dense" for j in jobs)
    jobs = prepare_searches(p, catalog, PipelineConfig(fts_weight=0, collect_fts_for_ablation=True))
    assert any(j["method"] == "fts" for j in jobs)


def test_embedding_index_contract_and_unindexed_document_fail_before_embedding():
    from types import SimpleNamespace

    from finrag.core.models import IndexConfig
    from finrag.core.tracing import Trace
    from finrag.retrieval.search import PlannedRetriever

    class Conn:
        def execute(self, *args):
            return SimpleNamespace(fetchall=lambda: [{"document_id": "OTHER_FY2024", "n": 1}])

    repo = SimpleNamespace(connection=Conn())
    embedder = SimpleNamespace(model="wrong-model", dimension=1024)
    ix = IndexConfig(name="test", chunk_size=512, overlap=64)
    with pytest.raises(ValueError, match="embedding_does_not_match"):
        PlannedRetriever(repo, embedder, Catalog([filing()]), ix)
    embedder.model = "voyage-4-lite"
    retriever = PlannedRetriever(repo, embedder, Catalog([filing()]), ix)
    with pytest.raises(PlanRejected, match="document_not_indexed"):
        retriever.search(plan(), PipelineConfig(), Trace("mock", {}))


def test_source_cache_is_bounded_and_eviction_does_not_truncate_requested_sources():
    from types import SimpleNamespace

    from finrag.retrieval.context import EvidenceStore

    def block(key):
        return Block(
            id=key,
            document_id="doc",
            ordinal=0,
            kind="text",
            section="Item 1",
            text="0123456789",
            start=0,
            end=10,
            locator={},
        ).model_dump()

    class Conn:
        def execute(self, sql, args):
            assert "- 'structured'" in sql
            return SimpleNamespace(fetchall=lambda: [{"payload": block(k)} for k in args[0]])

    store = EvidenceStore(SimpleNamespace(connection=Conn()), max_blocks=1, max_characters=12)
    result = store.blocks(["a", "b"])
    assert set(result) == {"a", "b"} and all(b.text == "0123456789" for b in result.values())
    assert len(store.cache) <= 1 and store.characters <= 12


@pytest.mark.parametrize(("ids", "status", "source", "error"), [
    (["first", "second"], "supported", "E7", None),
    (["first", "first"], "supported", "E7", "answer_need_mismatch"),
    (["first"], "supported", "E7", "answer_omitted_needs"),
    (["first", "invented"], "supported", "E7", "answer_need_mismatch"),
    (["first", "second"], "partial", "E7", "ambiguous_shared_gap"),
    (["first", "second"], "supported", "E8", "answer_invalid_citation"),
])
def test_shared_statement_validates_each_id_and_retains_one_rendering(ids, status, source, error):
    from finrag.answering.generation import parse_answer, validate_sections

    plan = {"needs": [{"id": key, "description": "Audit the evidence"} for key in ("first", "second")]}
    evidence = [{"citation": "E7", "text": "Costs declined as input prices fell."}]
    result = {"finish_reason": "stop", "answer": json.dumps({
        "sections": [{"need_ids": ids, "answer": f"原料价格下跌使成本下降[{source}]。", "status": status,
                      "citations": [source], "missing_evidence": [] if status == "supported" else ["金额"]}],
        "limitations": [],
    })}
    if error:
        with pytest.raises(PlanRejected, match=error):
            validate_sections(parse_answer(result, shared=True).per_need(), plan, evidence)
        return

    class Model:
        def generate(self, messages, **kwargs):
            return result

    data = {"plan": plan, "runtime_evidence": evidence, "inputs": {
        "original_question": "成本走势？原因？", "reading_context": "", "confirmed_context": {}, "as_of": "2026-03-01",
    }}
    output = generate_answer(data, Model(), research_view=True, writer_plan=plan)
    assert output["answer"].count("原料价格下跌") == 1
    assert output["presentation_audit"]["section_needs"] == [ids]
    assert [s["need_id"] for s in output["structured_answer"]["sections"]] == ids


def test_single_gap_with_supporting_context_stays_partial_for_both():
    from finrag.answering.generation import SharedAnswer

    receipt = {"need_ids": ["requested", "history"], "citations": ["E3"], "answer": "Only a total[E3]."}
    supported = SharedAnswer.model_validate({"sections": [{**receipt, "status": "supported"}]})
    assert supported.per_need().sections[0].missing_evidence == []
    for gaps in ([], [" "]):
        invalid = SharedAnswer.model_validate({"sections": [{**receipt, "status": "partial", "missing_evidence": gaps}]})
        with pytest.raises(PlanRejected, match="answer_missing_without_explanation"):
            invalid.per_need({"history"})
    reply = SharedAnswer.model_validate({"sections": [
        {**receipt, "status": "partial", "missing_evidence": ["unavailable allocation"]},
    ]})
    with pytest.raises(PlanRejected, match="ambiguous_shared_gap"):
        reply.per_need()
    sections = reply.per_need({"history"}).sections
    assert [s.need_id for s in sections] == ["requested", "history"]
    assert all(s.status == "partial" and s.missing_evidence == ["unavailable allocation"] for s in sections)


@pytest.mark.parametrize("blocker", ["none", "dependency", "reference", "history", "ambiguous_quote"])
def test_research_presentation_preserves_contract_and_qualifications(blocker):
    question = "能否量化？再说变化的原因。"
    if blocker == "ambiguous_quote":
        question += "能否量化？"
    data = {
        "plan": {
            "needs": [
                {"id": "drivers", "source_quote": "变化的原因", "description": "Search the MD&A for cost drivers"},
                {"id": "amount", "source_quote": "能否量化" if blocker != "history" else "之前的问题",
                 "description": "Review the units for FY2025"},
            ],
            "tasks": [{"depends_on": ["inputs"] if blocker == "dependency" else []}],
            "temporal_scope": {"source": "catalog_default"}, "as_of": "2026-03-01",
            "companies": [{"ticker": "ABC", "report_years": [2025]}],
        },
        "inputs": {"original_question": question, "as_of": "2026-03-01",
                   "reading_context": "", "confirmed_context": None},
        "runtime_evidence": [{"citation": "E7", "text": "Manufacturing costs declined."}],
    }
    findings = {
        "sections": [
            {"need_id": "drivers", "status": "supported", "answer": "制造成本下降[E7]。",
             "citations": ["E7"], "missing_evidence": []},
            {"need_id": "amount", "status": "partial", "citations": ["E7"],
             "answer": ("根据上述信息，" if blocker == "reference" else "") + "FY2025 无法量化[E7]。",
             "missing_evidence": ["缺少可比的前期金额", "缺少可比的前期金额"]},
        ],
        "limitations": ["只限合并口径", "金额为百万美元", "只限合并口径"],
    }

    class Model:
        def generate(self, messages, **kwargs):
            return {"answer": json.dumps(findings), "finish_reason": "stop"}

    original = generate_answer(data, Model())
    result = generate_answer(data, Model(), research_view=True)
    for key in ("messages", "prompt_version", "structured_answer", "raw_json_answer"):
        assert result[key] == original[key]
    assert "Search the MD&A" in original["answer"] and "Search the MD&A" not in result["answer"]
    assert "###" not in result["answer"]
    assert result["answer"].startswith("资料范围") and result["answer"].count("资料范围") == 1
    assert result["answer"].count("缺少可比的前期金额") == result["answer"].count("只限合并口径") == 1
    assert result["answer"].count("[E7]") == 2 and "金额为百万美元" in result["answer"]
    assert result["presentation_audit"]["display_order"] == (
        ["amount", "drivers"] if blocker == "none" else ["drivers", "amount"]
    )


@pytest.mark.parametrize("body", ["Yes. [E1]", "不能[E1]。", "$78.00 [E1].", "45%[E1]。", "库存减少[E1]。"])
def test_research_presentation_keeps_context_for_fragments_or_missing_period(body):
    from types import SimpleNamespace

    from finrag.answering.generation import _research_view

    label = "Reported amount in 2024" if "库存" in body else "Reported amount"
    section = SimpleNamespace(need_id="item", answer=body, missing_evidence=[])
    reply = SimpleNamespace(sections=[section], limitations=[])
    plan = {"needs": [{"id": "item", "description": label}]}
    text, _ = _research_view(reply, plan, "金额？", None)
    assert label in text and body in text


def test_exclusive_source_preserves_prior_columns_and_rejects_scope_drift():
    catalog = Catalog([filing(year=year) for year in (2023, 2024, 2025)])
    req = Request(question="ACME 只用 FY2024 10-K，比较 FY2023 和 FY2024 收入", as_of="2026-10-11")
    assert validate_plan(plan(), req, catalog, PipelineConfig())
    for years in ([2023], [2023, 2024]):
        wrong = plan()
        wrong.companies[0].report_years = years
        with pytest.raises(PlanRejected, match="exclusive_filing_scope_changed"):
            validate_plan(wrong, req, catalog, PipelineConfig())
    for suffix, reason in [
        ("比较 FY2024 和 FY2025 收入", "incompatible_filing_comparison_year"),
        ("排除 FY2024 收入", "explicit_report_year_exclusion_lost"),
        ("另查 FY2023 年报收入", "explicit_report_year_lost"),
    ]:
        req.question = "ACME 只用 FY2024 10-K，" + suffix
        with pytest.raises(PlanRejected, match=reason):
            validate_plan(plan(), req, catalog, PipelineConfig())


@pytest.mark.parametrize(("text", "form"), [
    ("ACME 只用 FY2024 10-K，比较 FY2023 和 FY2024 收入", "10-K"),
    ("只用 ACME FY2024 10-K，比较 FY2023 和 FY2024 收入", "10-K"),
    ("仅依据 ACME 的 FY2024 10-K/A，比较 FY2023 和 FY2024 收入", "10-K/A"),
    ("Use only ACME's FY2024 Form 10-K/A, compare FY2023 and FY2024 收入", "10-K/A"),
    ("ACME FY2024 收入，排除 10-K/A", "10-K"),
    ("仅凭 ACME FY2024 年报（Form 10-K/A），查收入", "10-K/A"),
    ("只看 ACME FY2024 10-K，排除 10-K/A，查收入", "10-K"),
    ("Using only ACME's 10-K, show FY2024 收入", "10-K"),
])
def test_shared_filing_constraint_across_workers_and_search_channels(text, form):
    from finrag.financial.delivery import filing_scope

    base = filing()
    amended = base.model_copy(update={"id": "amended", "form": "10-K/A", "filed_at": "2025-01-01"})
    catalog = Catalog([base, amended, filing(year=2023)])
    req = Request(question=text, as_of="2026-10-11")
    selected = base.id if form == base.form else amended.id
    proposal = plan()
    cfg = PipelineConfig(fts_weight=1)
    assert validate_plan(proposal, req, catalog, cfg)
    audit = {}
    assert filing_scope(req, None, catalog, proposal, {"ACME"}, [], audit=audit) == ((selected,), True)
    assert audit["source_constraint"]["document_ids"] == [selected]
    assert audit["source_constraint"]["filings"][0]["form"] == form
    jobs = prepare_searches(proposal, catalog, cfg, request=req)
    assert {j["method"] for j in jobs} == {"fts", "dense"}
    assert all(j["documents"] == [selected] for j in jobs)


@pytest.mark.parametrize("mismatch", ["confirmed", "cutoff", "handoff", "two_forms", "missing_peer"])
def test_source_conflicts_never_widen_to_another_version(mismatch):
    from finrag.financial.delivery import filing_scope

    base = filing()
    amended = base.model_copy(update={"id": "revision", "form": "10-K/A", "filed_at": "2026-02-20"})
    catalog = Catalog([base, amended, filing("SECOND")])
    tickers = ("ACME", "SECOND") if mismatch == "missing_peer" else ("ACME",)
    proposal = plan(tickers)
    req = Request(question="只用 ACME FY2024 10-K/A，查收入", as_of=proposal.as_of)
    if mismatch == "confirmed":
        req.confirmed_context = {"report_document_id": base.id}
    if mismatch == "cutoff":
        req.as_of = proposal.as_of = date(2025, 10, 10)
    if mismatch == "handoff":
        req = req.within_documents([base.id])
    if mismatch == "two_forms":
        req.question = "只用 ACME FY2024 10-K 和 FY2024 10-K/A，查收入"
    if mismatch == "missing_peer":
        req.question = "ACME 和 SECOND 只用 FY2024 10-K/A，查收入"
    assert filing_scope(req, None, catalog, proposal, set(tickers), []) == ((), True)
    with pytest.raises(PlanRejected, match="exclusive_filing_unavailable"):
        prepare_searches(proposal, catalog, PipelineConfig(), request=req)


def test_internal_peer_projection_narrows_without_changing_the_wire_contract():
    base = filing()
    amended = base.model_copy(update={"id": "amended", "form": "10-K/A"})
    catalog = Catalog([base, amended])
    req = Request(question="ACME FY2024 收入", as_of=plan().as_of)
    scoped = req.within_documents([base.id])
    assert req.model_dump() == scoped.model_dump()
    assert "_source_documents" not in Request.model_json_schema()["properties"]
    assert all(job["documents"] == [base.id] for job in prepare_searches(plan(), catalog, PipelineConfig(), request=scoped))
    with pytest.raises(PlanRejected):
        prepare_searches(plan(), catalog, PipelineConfig(), request=scoped.within_documents([amended.id]))
    assert all(len(job["documents"]) == 2 for job in prepare_searches(plan(), catalog, PipelineConfig(), request=req))


@pytest.mark.parametrize("absence", ["这家公司没有披露估值。", "该年度报告不包含相关数据。", "The filing does not include the estimate."])
def test_unsearched_refusal_keeps_capability_but_not_absence_claims(absence):
    from finrag.agent.scope_gate import unsearched_limits

    reason = "本系统不提供估值服务。"
    assert unsearched_limits([reason + absence]) == ([reason], 1)
    assert unsearched_limits([absence])[0] == ["本轮没有检索年报，现有信息不足以核实这项请求。"]
    assert unsearched_limits(["信息截止日前没有可用的报告版本。"])[1] == 0


def test_unsearched_user_constraint_does_not_license_report_claim():
    from finrag.agent.scope_gate import unsearched_limits

    assert unsearched_limits(["用户未提供所需期间。"])[1] == 0
    assert unsearched_limits(["本应用不提供估值，且该报告未披露预测。"])[1] == 1


@pytest.mark.parametrize("violation", ["rewrite", "result"])
def test_repository_cannot_broaden_a_resolved_filing_scope(violation):
    from types import SimpleNamespace

    from finrag.core.models import IndexConfig
    from finrag.core.tracing import Trace
    from finrag.retrieval.search import PlannedRetriever

    base = filing()
    revision = base.model_copy(update={"id": "revision", "form": "10-K/A"})
    index = IndexConfig(name="test", chunk_size=512, overlap=64)
    calls = []

    class Repository:
        def prepare_jobs(self, jobs, plan):
            if violation == "rewrite":
                jobs[0]["documents"].append(revision.id)
            return jobs

        def search(self, index_id, documents, *args, **kwargs):
            assert documents == [base.id]
            calls.append(index_id)
            return [SimpleNamespace(chunk=SimpleNamespace(document_id=revision.id))]

        def execute(self, *args):
            return SimpleNamespace(fetchall=lambda: [{"document_id": f.id, "n": 1} for f in (base, revision)])

    repo = Repository()
    repo.connection = repo
    embedder = SimpleNamespace(model=index.embedding_model, dimension=index.dimension, events=[],
                               embed=lambda queries, **kwargs: [[0.0]] * len(queries))
    retriever = PlannedRetriever(repo, embedder, Catalog([base, revision]), index)
    req = Request(question="只用 ACME FY2024 10-K，查收入", as_of=plan().as_of)
    error = "source_constraint_widened" if violation == "rewrite" else "retrieved_document_outside_scope"
    with pytest.raises(PlanRejected, match=error):
        retriever.search(plan(), PipelineConfig(), Trace("mock", {}), req)
    assert len(calls) == int(violation == "result")


def test_named_form_year_is_not_a_second_operand():
    from finrag.agent.scope import explicit_fiscal_years

    assert explicit_fiscal_years("Use only ACME FY2024 Form 10-K/A, show FY2023 income") == {2023}


def test_filing_preferences_are_bound_to_issuer_and_period_for_both_workers():
    from finrag.agent.scope import FilingPreference, SourceConstraint
    from finrag.financial.delivery import filing_scope

    names = ("SAGE", "BAY")
    base = [filing(t) for t in names]
    catalog = Catalog(base + [f.model_copy(update={"form": "10-K/A", "id": f.id + "_rev"}) for f in base])
    proposal = plan(names)
    req = Request(question="SAGE FY2024 用原件，BAY FY2024 用更正稿，比较两家收入。", as_of=proposal.as_of)
    first = FilingPreference(ticker="SAGE", report_fy=2024, version="original", quote="SAGE FY2024 用原件")
    second = FilingPreference(ticker="BAY", report_fy=2024, version="amended", quote="BAY FY2024 用更正稿")
    scoped = req.with_filings([first, second])
    expected = ("BAY_FY2024_rev", "SAGE_FY2024")
    assert scoped.model_dump() == req.model_dump()
    decision = SourceConstraint.resolve(scoped, catalog, proposal.companies)
    assert decision.trace(catalog)["semantic_version_documents"] == list(expected)
    assert filing_scope(scoped, None, catalog, proposal, set(names), []) == (expected, True)
    jobs = prepare_searches(proposal, catalog, PipelineConfig(fts_weight=1), request=scoped)
    assert len(jobs) == 4 and all(j["documents"] == [next(d for d in expected if d.startswith(j["group"][0]))] for j in jobs)
    for bad in (first, second.model_copy(update={"quote": first.quote}),
                second.model_copy(update={"quote": "not a quote"}), second.model_copy(update={"report_fy": 2023})):
        assert not SourceConstraint.resolve(req.with_filings([first, bad]), catalog, proposal.companies).document_ids
    assert not SourceConstraint.resolve(scoped.within_documents([base[0].id]), catalog, proposal.companies).document_ids


def test_comparing_versions_is_a_research_read_not_a_unique_annual_operand():
    from finrag.agent.scope import FilingPreference
    from finrag.financial.delivery import filing_scope

    orig = filing()
    catalog = Catalog([orig, orig.model_copy(update={"id": "amendment", "form": "10-K/A"})])
    text = "Compare ACME FY2024 10-K and FY2024 10-K/A"
    rule = FilingPreference(ticker="ACME", report_fy=2024, version="compare", quote=text)
    req = Request(question=text, as_of=plan().as_of).with_filings([rule])
    assert set(prepare_searches(plan(), catalog, PipelineConfig(), request=req)[0]["documents"]) == {orig.id, "amendment"}
    assert filing_scope(req, None, catalog, plan(), {"ACME"}, []) == ((), True)
    with pytest.raises(PlanRejected):
        prepare_searches(plan(), Catalog([orig]), PipelineConfig(), request=req)


@pytest.mark.parametrize(("inline", "declared", "reason"), [
    ("E2", "E1", "answer_citation_mismatch"),
    ("E2", "E2", "answer_citation_outside_need"),
])
def test_section_citations_have_one_owner(inline, declared, reason):
    from finrag.answering.generation import Answer, validate_sections

    answer = Answer.model_validate({"sections": [{"need_id": "n1", "answer": f"Sales grew [{inline}]",
                                                  "status": "supported", "citations": [declared], "missing_evidence": []}]})
    evidence = [{"citation": "E1", "ticker": "ACME"}, {"citation": "E2", "ticker": "OTHER"}]
    with pytest.raises(PlanRejected, match=reason):
        validate_sections(answer, plan().model_dump(), evidence)


def test_edition_binding_never_expands_to_unrequested_planned_period():
    from finrag.agent.scope import FilingPreference, SourceConstraint

    catalog = Catalog([filing(), filing(year=2023)])
    planned = plan(companies=[{"ticker": "ACME", "source_mention": "ACME", "report_years": [2023, 2024]}])
    quote = "ACME FY2024 按最初提交的那份"
    rule = FilingPreference(ticker="ACME", report_fy=2024, version="original", quote=quote)
    request = Request(question=quote + "，比较两年收入", as_of=planned.as_of)
    for fy, expected in [(2024, ("ACME_FY2024",)), (2023, ())]:
        req = request.with_filings([rule.model_copy(update={"report_fy": fy})])
        assert SourceConstraint.resolve(req, catalog, planned.companies).document_ids == expected


def test_excluded_edition_and_unbound_comparison():
    from finrag.agent.scope import FilingPreference, SourceConstraint

    orig = filing()
    catalog = Catalog([orig, orig.model_copy(update={"form": "10-K/A", "id": "rev"})])
    req = Request(question="ACME 收入，排除 FY2024 10-K/A", as_of=plan().as_of)
    assert SourceConstraint.resolve(req, catalog, plan().companies).document_ids == (orig.id,)
    both = "Compare ACME FY2024 10-K and FY2024 10-K/A"
    rule = FilingPreference(ticker="ACME", report_fy=2024, version="amended", quote=both)
    req = Request(question=both, as_of=plan().as_of).with_filings([rule])
    assert not SourceConstraint.resolve(req, catalog, plan().companies).document_ids


def test_inline_citations_are_canonical_without_mutating_the_model_receipt():
    from finrag.answering.generation import Answer, validate_sections

    raw = {"need_id": "n1", "status": "supported", "missing_evidence": [],
           "answer": "Sales [E3], margin [E1], sales [E3]."}
    evidence = [{"ticker": "ACME", "citation": key} for key in ("E1", "E3")]
    for legacy in ({}, {"citations": []}, {"citations": ["E1"]}):
        answer = Answer.model_validate({"sections": [{**raw, **legacy}]})
        for _ in range(2):
            validate_sections(answer, plan().model_dump(), evidence)
            assert answer.sections[0].citations == ["E3", "E1"]
    assert "citations" not in raw
    for section, limits, sources in [
        ({"answer": "No source"}, [], evidence),
        ({"answer": "Sales [E1]", "citations": ["E3"]}, [], evidence),
        ({"answer": "Sales [E9]"}, [], evidence),
        ({"missing_evidence": ["Unverified [E7]"]}, [], evidence),
        ({}, ["Unverified [E7]"], evidence),
        ({}, [], evidence + evidence[:1]),
        ({}, [], [evidence[0], {"ticker": "OTHER", "citation": "E3"}]),
    ]:
        with pytest.raises(PlanRejected):
            validate_sections(Answer.model_validate({"sections": [{**raw, **section}], "limitations": limits}),
                              plan().model_dump(), sources)


@pytest.mark.parametrize("anchor", [True, False])
def test_entity_only_history_keeps_writer_focused_across_research_entries(anchor):
    from finrag.answering.generation import CURRENT_TURN_GUIDANCE

    q = "那家公司的租赁付款列在哪里？"
    data = {
        "inputs": {"original_question": q, "reading_context": "", "confirmed_context": {}, "as_of": "2025-10-01"},
        "plan": {"needs": [{"id": "kind", "source_quote": q, "description": "Lease classification"}],
                 "tasks": [], "companies": [{"ticker": "ORG", "report_years": [2024]}]},
        "conversation_resolution": {"intent": {
            "tickers": ["ORG"], "fact_years": [2024], "history_source_turn_ids": ["previous"] if anchor else [],
        }},
        "runtime_evidence": [{"citation": "E1", "text": "Lease payments are operating cash flows."}],
    }

    class Model:
        def generate(self, messages, **kwargs):
            assert (CURRENT_TURN_GUIDANCE in messages[0]["content"]) is anchor
            assert "业务层级" in messages[0]["content"]
            return {"finish_reason": "stop", "answer": json.dumps({
                "sections": [{"need_id": "kind", "answer": "经营现金流[E1]。", "status": "supported",
                              "missing_evidence": []}], "limitations": [],
            })}

    a = generate_answer(data, Model())
    b = generate_answer(data, Model(), research_view=True)
    assert a["messages"] == b["messages"] and a["prompt_version"] == b["prompt_version"]
