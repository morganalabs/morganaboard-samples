"""The SDK models are the contract: the test input is real, and a script cannot write an off-contract field."""

import json

import pytest

pytest.importorskip("mb.entities", reason="the SDK is not installed")

from mb.entities import Example
from pydantic import ValidationError
from sample_helpers import FIXTURES, make_case
from sdk_contract import check_captured, check_completed, check_pulled, undeclared

OUTPUTS = {"response": "r", "environment": {"user_time": "2026-01-01T10:00:00Z"}}
SAMPLE = {"inputs": {"messages": [{"role": "user", "content": "q"}]}, "outputs": OUTPUTS}


def test_the_pulled_item_fixtures_are_sdk_examples():
    lines = [x for x in (FIXTURES / "cases.jsonl").read_text().splitlines() if x.startswith("{")]
    assert len(lines) == 3
    for line in lines:
        check_pulled(json.loads(line))
    check_pulled(make_case())
    assert Example.model_validate(make_case()["example"]).inputs.metadata.dimensions == {"topic": "refunds"}  # type: ignore[union-attr]


def test_a_captured_sample_is_checked_with_the_sdk_model():
    check_captured(SAMPLE)
    check_captured({**SAMPLE, "outputs": {"environment": OUTPUTS["environment"]}})  # No response: allowed.
    with pytest.raises(ValidationError):
        check_captured({**SAMPLE, "outputs": {**OUTPUTS, "response": 5}})  # A wrong type.
    with pytest.raises(ValidationError):
        check_captured({"inputs": {"messages": []}, "outputs": OUTPUTS})


def test_a_field_the_sdk_does_not_declare_is_found():
    with pytest.raises(AssertionError, match="agent_message"):
        check_captured({**SAMPLE, "outputs": {**OUTPUTS, "agent_message": "r"}})
    with pytest.raises(AssertionError, match="source_log"):
        check_captured({**SAMPLE, "outputs": {**OUTPUTS, "environment": {**OUTPUTS["environment"], "source_log": "x"}}})
    assert undeclared(Example.model_validate({**SAMPLE, "extra_thing": 1})) == [".extra_thing"]


def test_a_completed_line_is_checked_with_the_sdk_models():
    ok = make_case()
    ok["example"]["outputs"] = OUTPUTS
    check_completed({**ok, "failed": False})
    check_completed({**make_case(), "failed": True, "error": "x"})  # A failure has no outputs.
    with pytest.raises(AssertionError):
        check_completed({**ok, "failed": True})
    with pytest.raises(AssertionError, match="agent_message"):
        check_completed({**ok, "example": {**ok["example"], "outputs": {**OUTPUTS, "agent_message": "r"}}})
    with pytest.raises(ValidationError):
        check_completed({**ok, "example": {**ok["example"], "outputs": {**OUTPUTS, "trace": "no"}}})
