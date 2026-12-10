"""Optional Data Agent judgment over vetted tool choices for a single assignment."""

import json
from typing import Literal

from pydantic import ValidationError

from finrag.agent.planner import Contract

SKILL = """Choose the one registered data operation that satisfies the quoted financial objective.
lookup reports filed values, difference returns target 1 minus target 2, and yoy returns percent change.
Reply with JSON {"selection":"primary"}, {"selection":"alternate"}, or {"selection":"unclear"}.
Return unclear if both operations are required, the formula is ambiguous, or neither operation answers it.
You cannot change the company, periods, metric, or filing scope. Do not supply any financial amounts or SQL."""


class ToolSelection(Contract):
    selection: Literal["primary", "alternate", "unclear"]


def select_tool(delegation, model):
    payload = {
        "objective": delegation.objective,
        "primary": delegation.task.model_dump(mode="json"),
        "alternate": delegation.alternate.model_dump(mode="json"),
    }
    response = model.generate(
        [{"role": "system", "content": SKILL}, {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
        purpose="data_tool_selection", max_tokens=96, json_object=True,
    )
    if response["finish_reason"] != "stop":
        return None
    try:
        selection = ToolSelection.model_validate_json(response["answer"]).selection
    except ValidationError:
        return None
    return {"primary": delegation.task, "alternate": delegation.alternate}.get(selection)
