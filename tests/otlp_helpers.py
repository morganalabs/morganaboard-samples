"""Build OTLP protobuf requests for the capture-otlp tests."""

import gzip
import json

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from sample_helpers import FIXTURES

TRACE_A = "a" * 32
TRACE_B = "b" * 32
T0 = 1_700_000_000 * 10**9
SECOND = 10**9


def genai_call(last_user: str, reply: str | None, system: str | None = "Be brief.") -> dict:
    messages = [{"role": "user", "parts": [{"type": "text", "content": last_user}]}]
    if system:
        messages.insert(0, {"role": "system", "parts": [{"type": "text", "content": system}]})
    attrs: dict = {"gen_ai.input.messages": json.dumps(messages)}
    if reply is not None:
        out = [{"role": "assistant", "parts": [{"type": "text", "content": reply}]}]
        attrs["gen_ai.output.messages"] = json.dumps(out)
    return attrs


def oi_call(last_user: str, reply: str | None) -> dict:
    attrs: dict = {
        "openinference.span.kind": "LLM",
        "llm.input_messages.0.message.role": "system",
        "llm.input_messages.0.message.content": "Be brief.",
        "llm.input_messages.1.message.role": "user",
        "llm.input_messages.1.message.content": last_user,
    }
    if reply is not None:
        attrs["llm.output_messages.0.message.role"] = "assistant"
        attrs["llm.output_messages.0.message.content"] = reply
    return attrs


def add_span(
    request,
    trace_id=TRACE_A,
    span_id="0000000000000001",
    parent="",
    start=0,
    end=1,
    attributes=None,
    trace_state="",
    raw_start=None,
    raw_end=None,
):
    """Times are seconds after T0. `trace_id` etc. are hex strings (may be wrong on purpose)."""
    s = request.resource_spans[0].scope_spans[0].spans.add() if request.resource_spans else None
    if s is None:
        s = request.resource_spans.add().scope_spans.add().spans.add()
    s.trace_id = bytes.fromhex(trace_id)
    s.span_id = bytes.fromhex(span_id)
    s.parent_span_id = bytes.fromhex(parent)
    s.start_time_unix_nano = T0 + start * SECOND if raw_start is None else raw_start
    s.end_time_unix_nano = T0 + end * SECOND if raw_end is None else raw_end
    s.trace_state = trace_state
    for key, value in (attributes or {}).items():
        a = s.attributes.add()
        a.key = key
        a.value.string_value = value
    return s


def export(*specs) -> bytes:
    """Each spec is a dict of add_span keywords."""
    request = ExportTraceServiceRequest()
    for spec in specs:
        add_span(request, **spec)
    return request.SerializeToString()


def gz(body: bytes) -> bytes:
    return gzip.compress(body)


def set_any_value(target, value) -> None:
    if isinstance(value, bool):
        target.bool_value = value
    elif isinstance(value, int):
        target.int_value = value
    elif isinstance(value, float):
        target.double_value = value
    elif isinstance(value, list):
        for item in value:
            set_any_value(target.array_value.values.add(), item)
    else:
        target.string_value = str(value)


def body_of_a_recording(name: str, trace_state: str | None = None) -> bytes:
    """The OTLP request of a recording: one JSON line per span, as an exporter sent it. See fixtures/README.md."""
    request = ExportTraceServiceRequest()
    scope_spans = request.resource_spans.add().scope_spans.add()
    for line in (FIXTURES / f"recorded_{name}.jsonl").read_text().splitlines():
        rec = json.loads(line)
        span = scope_spans.spans.add()
        span.trace_id = bytes.fromhex(rec["trace_id"])
        span.span_id = bytes.fromhex(rec["span_id"])
        span.parent_span_id = bytes.fromhex(rec["parent_span_id"] or "")
        span.name = rec["name"]
        span.start_time_unix_nano = rec["start_ns"]
        span.end_time_unix_nano = rec["end_ns"]
        span.trace_state = trace_state if trace_state is not None else (rec["trace_state"] or "")
        for key, value in rec["attributes"].items():
            attribute = span.attributes.add()
            attribute.key = key
            set_any_value(attribute.value, value)
    return request.SerializeToString()
