"""The SDK models are the real contract of a sample line. The scripts must not import them: the tests do.

The SDK (`morgana-bench-sdk`, module `mb`) is not public yet. Without it, the checks here do nothing and the
tests that need it are skipped. CI installs it, and fails without it. The server allows a captured sample to
have no `outputs.response`: `CapturedExample` allows it too.
"""

import json
import os
from typing import Any

from pydantic import BaseModel

try:
    from mb.entities import Example, Outputs
except ImportError:
    if os.environ.get("CI"):
        raise  # CI must run the SDK checks.
    Example = Outputs = CapturedExample = None
else:

    class CapturedOutputs(Outputs):
        response: str = ""

    class CapturedExample(Example):
        outputs: CapturedOutputs | None = None  # type: ignore[assignment]


def undeclared(value: Any, path: str = "") -> list[str]:
    """Paths of the fields below `value` that the SDK does not declare (the models accept them as extras)."""
    found: list[str] = []
    if isinstance(value, BaseModel):
        found += [f"{path}.{key}" for key in (value.model_extra or {})]
        for name in type(value).model_fields:
            found += undeclared(getattr(value, name), f"{path}.{name}")
    elif isinstance(value, list):
        for i, item in enumerate(value):
            found += undeclared(item, f"{path}[{i}]")
    elif isinstance(value, dict):
        for key, item in value.items():
            found += undeclared(item, f"{path}.{key}")
    return found


def contained(written: Any, dumped: Any) -> bool:
    """Every field the script wrote is in the dump, with the same value (the dump may add SDK defaults)."""
    if isinstance(written, dict):
        return isinstance(dumped, dict) and all(k in dumped and contained(v, dumped[k]) for k, v in written.items())
    if isinstance(written, list):
        return isinstance(dumped, list) and len(written) == len(dumped) and all(map(contained, written, dumped))
    return written == dumped


def round_trip(model: BaseModel, written: dict) -> None:
    dumped = model.model_dump(mode="json", exclude_none=True)
    assert contained(written, dumped), f"the SDK model changed what the script wrote:\n{written}\n{dumped}"
    assert not undeclared(model), f"fields the SDK does not declare: {undeclared(model)}"


def check_captured(line: str | dict) -> None:
    """A line of `capture-*.py` is a valid captured sample and has only declared fields."""
    written = json.loads(line) if isinstance(line, str) else line
    if CapturedExample is None:
        return
    round_trip(CapturedExample.model_validate(written), written)


def check_pulled(item: dict) -> None:
    """The `example` of a pulled benchmark item is an SDK Example."""
    if Example is None:
        return
    example = Example.model_validate(item["example"])
    assert not undeclared(example), f"fields the SDK does not declare: {undeclared(example)}"


def check_completed(item: dict) -> None:
    """A line of `feed-*.py`: a success has SDK `Outputs`, a failure has `failed: true` and no outputs."""
    if Example is None:
        return
    example = Example.model_validate(item["example"])
    assert not undeclared(example), f"fields the SDK does not declare: {undeclared(example)}"
    if item.get("failed"):
        assert example.outputs is None, "a failed line must have no outputs"
        return
    outputs = Outputs.model_validate(item["example"]["outputs"])
    round_trip(outputs, item["example"]["outputs"])
    assert outputs.response
