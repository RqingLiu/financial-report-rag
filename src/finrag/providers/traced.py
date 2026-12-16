"""Model span adapter shared by graph and reference orchestration."""

from finrag.providers.llm import BudgetExceeded


class TracedModel:
    def __init__(self, llm, trace):
        self.llm, self.trace = llm, trace

    def generate(self, messages, **kwargs):
        return self._call(self.llm.generate, messages, kwargs)

    def generate_structured(self, messages, response_format, max_tokens=420, *, purpose="supervisor_planning"):
        return self._call(self.llm.generate_structured, messages, {
            "response_format": response_format, "max_tokens": max_tokens, "purpose": purpose,
        })

    def _call(self, generate, messages, kwargs):
        from finrag.agent.policy import current_control

        if control := current_control():
            control.before_model()
        with self.trace.stage("llm_call", {"messages": messages, **kwargs}) as s:
            try:
                result = generate(messages, **kwargs)
            except BudgetExceeded as exc:
                s["outputs"] = {"reservation_refused": exc.reservation}
                raise
            s["outputs"] = result
            if control:
                control.check()
            return result
