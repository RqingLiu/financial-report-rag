"""Identify omitted issuer context from registered aliases and visible user history."""

from dataclasses import dataclass

from finrag.agent.planner import Catalog, ConfirmedContext


@dataclass(frozen=True)
class IssuerOmission:
    reason: str
    candidates: tuple[str, ...] = ()
    source_turn_id: str | None = None

    @property
    def requires_resolution(self) -> bool:
        return self.reason in {"omitted_issuer", "ambiguous_omitted_issuer"}


def issuer_omission(
    text: str,
    history: list[dict[str, str]],
    catalog: Catalog,
    scope: ConfirmedContext | None = None,
    *,
    topic_switch: bool = False,
) -> IssuerOmission:
    """A routing hint. No company is injected into the user's confirmed scope."""
    if topic_switch:
        return IssuerOmission("topic_switch")
    explicit = catalog.mentions(text)
    excluded = catalog.explicit_exclusions(text)
    if explicit - excluded:
        return IssuerOmission("issuer_already_named")

    confirmed = set()
    if scope:
        excluded |= set(scope.excluded_tickers)
        confirmed.update(company.ticker for company in scope.companies or [])
        if scope.ticker:
            confirmed.add(scope.ticker)
    candidates, anchor = confirmed, None
    if not candidates:
        for message in reversed(history):
            mentions = catalog.mentions(message["user"])
            if mentions:
                candidates = mentions - catalog.explicit_exclusions(message["user"])
                anchor = message["turn_id"]
                break
            if message.get("interaction") == "topic_switch":
                break

    candidates = (candidates & catalog.companies.keys()) - excluded
    if not candidates:
        return IssuerOmission("no_eligible_prior_issuer", source_turn_id=anchor)
    reason = "omitted_issuer" if len(candidates) == 1 else "ambiguous_omitted_issuer"
    return IssuerOmission(reason, tuple(sorted(candidates)), anchor)
