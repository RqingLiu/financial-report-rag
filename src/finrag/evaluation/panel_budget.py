"""A per-panel ledger binding for isolated evaluation workers, including older snapshots."""

from finrag.providers import llm as runtime


def panel_budget(path, *, account, stop, authorization, scope_id, limit, accounting=runtime):
    """Bind every worker thread to the same cap and the active runtime's failure types.

    Use the default module for the current runtime. An older snapshot that cannot
    read account-scoped rows may receive the experiment's accounting module.
    """
    if not scope_id:
        raise ValueError("missing_panel_id")

    class ScopedBudget(accounting.Budget):
        def snapshot(self, *, read_only=False):
            with accounting.budget_scope(scope_id, limit):
                return super().snapshot(read_only=read_only)

        def reserve(self, amount, provider, purpose):
            with accounting.budget_scope(scope_id, limit):
                try:
                    return super().reserve(amount, provider, purpose)
                except accounting.BudgetExceeded as exc:
                    if isinstance(exc, runtime.BudgetExceeded):
                        raise
                    denied = runtime.BudgetExceeded(str(exc))
                    denied.code = exc.code
                    denied.reservation = exc.reservation
                    raise denied from exc
                except accounting.ProviderFailure as exc:
                    if isinstance(exc, runtime.ProviderFailure):
                        raise
                    raise runtime.ProviderFailure(exc.code, exc.status_code) from exc

    return ScopedBudget(path, stop, authorization_usd=authorization, account=account)
