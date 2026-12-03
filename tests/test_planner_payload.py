import json

from test_planning import filing
from test_temporal_scope import annotated

from finrag.agent.planner import (
    Catalog,
    PipelineConfig,
    Request,
    compact_planner_payload,
    plan_request,
)


def test_compacting_schema_preserves_property_names_and_literal_values():
    literal = {"title": "a disclosed name", "space": "keep these spaces"}
    payload = {
        "request": {"title": "my report question"},
        "response_contract": {
            "title": "Envelope",
            "$defs": {"title": {"title": "Title schema", "type": "object", "default": literal}},
            "required": ["title"],
            "properties": {
                "title": {"title": "Title", "$ref": "#/$defs/title", "examples": [literal]},
                "path": {"anyOf": [{"title": "text", "type": "string", "minLength": 3}, False]},
            },
            "additionalProperties": False,
        },
    }
    result = json.loads(compact_planner_payload(payload))
    assert result["request"] == payload["request"]
    assert result["response_contract"] == {
        "$defs": {"title": {"type": "object", "default": literal}},
        "required": ["title"],
        "properties": {
            "title": {"$ref": "#/$defs/title", "examples": [literal]},
            "path": {"anyOf": [{"type": "string", "minLength": 3}, False]},
        },
        "additionalProperties": False,
    }
    assert payload["response_contract"]["title"] == "Envelope"


def test_compact_planner_has_separate_cache_and_same_scope_repair(tmp_path):
    request = Request(question="ACME FY2024收入", as_of="2026-10-11")
    catalog = Catalog([filing(), filing(year=2027, day="2027-02-20")])
    valid = annotated(source="user_question", quote="FY2024", analysis="FY2024 facts")
    invalid = valid.model_copy(
        update={"temporal_scope": valid.temporal_scope.model_copy(update={"source_quote": "FY2027"})}
    ).model_dump_json()

    class Model:
        def __init__(self):
            self.calls = []

        def generate(self, messages, **kwargs):
            self.calls.append(messages)
            assert kwargs == {"max_tokens": 4096, "json_object": True, "purpose": "query_planning"}
            return {
                "finish_reason": "stop",
                "answer": invalid if len(self.calls) == 1 else valid.model_dump_json(),
            }

    legacy_model, compact_model = Model(), Model()
    legacy_config = PipelineConfig()
    compact_config = PipelineConfig(compact_planner_payload=True)
    old, original = plan_request(request, catalog, legacy_config, legacy_model, tmp_path)
    new, compact = plan_request(request, catalog, compact_config, compact_model, tmp_path)
    assert old == new == valid
    assert original["repairs"] == compact["repairs"] == 1
    assert original["cache_key"] != compact["cache_key"]
    assert compact["prompt_version"] == original["prompt_version"] + "-compact-schema-v1"
    first_old, first_new = legacy_model.calls[0], compact_model.calls[0]
    assert first_old[0] == first_new[0]
    original_body = json.loads(first_old[1]["content"])
    compact_body = json.loads(first_new[1]["content"])
    schema = compact_body.pop("response_contract")
    assert "temporal_scope" in schema["required"]
    assert schema["properties"]["temporal_scope"] == {"$ref": "#/$defs/TemporalScope"}
    assert "title" not in schema["$defs"]["TemporalScope"]
    assert schema["$defs"]["TemporalScope"]["required"] == (
        original_body.pop("response_contract")["$defs"]["TemporalScope"]["required"]
    )
    assert original_body == compact_body
    assert legacy_model.calls[1][2:] == compact_model.calls[1][2:]
    assert compact_model.calls[1][:2] == first_new
    assert "temporal_scope_quote_not_in_source" in compact_model.calls[1][-1]["content"]
    for config, model in ((legacy_config, legacy_model), (compact_config, compact_model)):
        result, event = plan_request(request, catalog, config, model, tmp_path)
        assert result == valid and event["cached"] and len(model.calls) == 2
