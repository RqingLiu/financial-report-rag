"""Deterministic source validity and bounded merge; relevance is an injected decision."""

from datetime import date
from typing import Protocol

from pydantic import Field

from finrag.agent.planner import ConfirmedContext, Contract
from finrag.agent.state import EvidenceRef
from finrag.core.files import digest


class SourceBlock(Contract):
    document_id: str
    accession: str
    document_hash: str
    publication_id: str
    filed_at: date
    ticker: str
    report_fy: int
    block_id: str
    text: str
    chunk_spans: dict[str, list[tuple[int, int]]] = Field(default_factory=dict)


class SourceReader(Protocol):
    def read(self, ref: EvidenceRef) -> SourceBlock | None: ...


class GapJob(Contract):
    need_id: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=1, max_length=700)
    tickers: list[str] = Field(min_length=1, max_length=12)
    report_years: list[int] = Field(min_length=1, max_length=20)


def validate_reference(ref, source, scope: ConfirmedContext, cutoff, *, relevant=False):
    """Offsets are block-relative. Does not certify accounting semantics or relevance."""
    code, text = None, ""
    if source is None:
        code = "source_or_publication_missing"
    else:
        for field in (
            "document_id",
            "accession",
            "document_hash",
            "publication_id",
            "filed_at",
            "block_id",
            "report_fy",
        ):
            if getattr(ref, field) != getattr(source, field):
                code = field + "_mismatch"
                break
        if not code and (ref.filed_at > cutoff):
            code = "after_cutoff"
        companies = {c.ticker: c.report_years for c in scope.companies or []}
        if scope.ticker:
            companies[scope.ticker] = scope.report_years or []
        if not code and (
            source.ticker in scope.excluded_tickers
            or (companies and source.ticker not in companies)
        ):
            code = "company_out_of_scope"
        if (
            not code
            and companies.get(source.ticker)
            and source.report_fy not in companies[source.ticker]
        ):
            code = "report_year_out_of_scope"
        if (
            not code
            and scope.report_years
            and not companies
            and source.report_fy not in scope.report_years
        ):
            code = "report_year_out_of_scope"
        if not code and scope.report_document_id and ref.document_id != scope.report_document_id:
            code = "document_out_of_scope"
        if not code and (ref.start < 0 or ref.end > len(source.text) or ref.end <= ref.start):
            code = "invalid_span"
        if (
            not code
            and ref.chunk_id
            and not any(
                a <= ref.start and ref.end <= b for a, b in source.chunk_spans.get(ref.chunk_id, [])
            )
        ):
            code = "chunk_span_mismatch"
        if not code:
            text = source.text[ref.start : ref.end]
            if not ref.quote_hash or ref.quote_hash != digest(text):
                code = "quote_hash_mismatch"
        if not code and not relevant:
            code = "relevance_not_confirmed"
    return {
        "reference_id": ref.id,
        "source_turn_id": ref.source_turn_id,
        "accepted": code is None,
        "reason": code or "source_valid_and_fixture_relevant",
        "text": text if code is None else "",
        "semantic_validation": "not_certified",
    }


def validate_gaps(jobs: list[GapJob], scope: ConfirmedContext, *, max_jobs=16):
    if len(jobs) > max_jobs:
        raise ValueError("gap_job_budget_exceeded")
    allowed = {c.ticker: set(c.report_years) for c in scope.companies or []}
    if scope.ticker:
        allowed[scope.ticker] = set(scope.report_years or [])
    for job in jobs:
        for ticker in job.tickers:
            if (
                ticker in scope.excluded_tickers
                or ticker not in allowed
                or not set(job.report_years) <= allowed[ticker]
            ):
                raise ValueError("gap_job_out_of_scope")
    return jobs


def merge_references(items, *, max_items=30, max_characters=24000):
    """Merge validated (ref,text,reused) tuples under one shared context cap."""
    seen, merged, mapping, used = set(), [], {}, 0
    for ref, text, reused in items:
        key = (ref.document_id, ref.block_id, ref.start, ref.end, ref.document_hash)
        if key in seen:
            continue
        if len(merged) >= max_items or used + len(text) > max_characters:
            continue
        seen.add(key)
        used += len(text)
        citation = f"E{len(merged) + 1}"
        local = ref.model_copy(update={"id": citation, "validation_version": "source-v1"})
        merged.append(local)
        mapping[citation] = {
            "source_turn_id": ref.source_turn_id,
            "previous_id": ref.id,
            "document_id": ref.document_id,
            "text": text,
            "reused": reused,
            "report_fy": ref.report_fy,
            "actual_period": ref.actual_period,
            "unit": ref.unit,
            "currency": ref.currency,
            "basis": ref.basis,
        }
    return merged, mapping


class PublishedSourceReader:
    """Read-only adapter over the existing published LiveStore; not enabled in the mock UI."""

    def __init__(self, store):
        self.store = store

    def read(self, ref):
        from psycopg import sql

        s = self.store
        row = s.connection.execute(
            sql.SQL(
                "SELECT d.metadata,p.signature,b.payload FROM {} d JOIN {} p ON p.document_id=d.id "
                "JOIN {} b ON b.document_id=d.id WHERE d.id=%s AND b.id=%s AND p.index_id=%s"
            ).format(s.table("documents"), s.table("publications"), s.table("blocks")),
            (ref.document_id, ref.block_id, s.index_id),
        ).fetchone()
        if not row:
            return None
        metadata, block = row["metadata"], row["payload"]
        spans = {}
        if ref.chunk_id:
            chunk = s.connection.execute(
                sql.SQL(
                    "SELECT payload FROM {} WHERE id=%s AND document_id=%s AND index_id=%s"
                ).format(s.table("chunks")),
                (ref.chunk_id, ref.document_id, s.index_id),
            ).fetchone()
            if chunk:
                spans[ref.chunk_id] = [
                    (p["start"], p["end"])
                    for p in chunk["payload"]["spans"]
                    if p["block_id"] == ref.block_id
                ]
        return SourceBlock(
            document_id=ref.document_id,
            accession=metadata["accession"],
            document_hash=metadata.get("sha256") or "missing",
            publication_id=row["signature"],
            filed_at=metadata["filed_at"],
            ticker=metadata["ticker"],
            report_fy=metadata["fiscal_year"],
            block_id=ref.block_id,
            text=block["text"],
            chunk_spans=spans,
        )
