"""capture-otlp.py reads the spans of real instrumentations. See fixtures/README.md for the recordings."""

import re

import pytest
from otlp_helpers import body_of_a_recording
from sample_helpers import FIXTURES, SAMPLES

USER = "What is 6 times 7?"
ANSWER = "6 times 7 is 42."
# recording name -> (user message, agent message). Each one makes exactly one sample.
WITH_CONTENT = {
    "otel_openai_v2": (USER, ANSWER),
    "openllmetry_openai": (USER, ANSWER),
    "openllmetry_openai_old": (USER, ANSWER),
    "logfire_openai": (USER, ANSWER),
    "openinference_openai": (USER, ANSWER),
    "langchain_openinference": (USER, ANSWER),  # Chain, retriever and model spans in one trace.
    "llamaindex_openinference": (USER, " ".join(["text"] * 20)),  # A wrapper span and a provider span.
    "pydantic_ai_logfire": (USER, ANSWER),  # One tool call: two model calls, the reply is in the last.
    "otel_fastapi": (USER, ANSWER),  # Model span built by hand, with a FastAPI request span around it.
}
# Instrumentations that left the message text out. The default of the official OpenTelemetry one, and a setting.
WITHOUT_CONTENT = ["otel_openai_v2_default", "openinference_openai_hidden"]


def run(cap, name, trace_state=None):
    spans, invalid, marked = cap.decode(body_of_a_recording(name, trace_state), None)
    assert invalid == 0
    cap.ingest(spans, marked)
    cap.clock[0] += 200
    cap.tick()


@pytest.mark.parametrize("name", sorted(WITH_CONTENT))
def test_a_recording_gives_one_sample(cap, name):
    run(cap, name, trace_state="")  # The FastAPI recording was made with a benchmark marker: take it off.
    assert len(cap.printed) == 1
    sample = cap.printed[0]
    assert sample["inputs"]["messages"][-1] == {"role": "user", "content": WITH_CONTENT[name][0]}
    assert sample["outputs"]["response"] == WITH_CONTENT[name][1]


@pytest.mark.parametrize("name", sorted(WITH_CONTENT))
def test_a_recording_with_the_benchmark_marker_gives_nothing(cap, name):
    run(cap, name, trace_state="mb=run-1")
    assert cap.printed == []
    assert cap.stats["benchmark_traces_dropped"] == 1


def test_the_fastapi_recording_carries_the_marker_it_was_sent(cap):
    run(cap, "otel_fastapi")  # Replayed as recorded: the request had "tracestate: mb=bench-1".
    assert cap.printed == []
    assert cap.stats["benchmark_traces_dropped"] == 1


def test_recordings_without_content_give_no_sample_a_counter_and_one_warning(cap, capsys):
    for name in WITHOUT_CONTENT:
        run(cap, name)
    assert cap.printed == []
    assert cap.stats["no_content_traces"] == 2
    assert cap.stats["unmapped_traces"] == 0
    err = capsys.readouterr().err
    assert err.count("no message text") == 1  # One line, the first time only.
    assert "CAPTURE_MESSAGE_CONTENT=SPAN_ONLY" in err


def test_the_tool_loop_gives_the_first_user_message_and_the_final_reply(cap):
    run(cap, "pydantic_ai_logfire", trace_state="")
    messages = cap.printed[0]["inputs"]["messages"]
    assert messages == [{"role": "user", "content": USER}]  # No system message, no tool turn.


# ---- The docs, the recordings and the tests say the same thing ----

DOC_NAMES = re.compile(r"recorded_(\w+)")


def names_in(path):
    return set(DOC_NAMES.findall(path.read_text()))


def test_the_docs_list_every_recording_and_every_recording_has_a_test():
    on_disk = {p.name.removeprefix("recorded_").removesuffix(".jsonl") for p in FIXTURES.glob("recorded_*.jsonl")}
    tested = set(WITH_CONTENT) | set(WITHOUT_CONTENT)
    script_text = (SAMPLES / "capture-otlp.py").read_text().split('"""')[1]
    in_script = set(DOC_NAMES.findall(script_text))
    in_readme = names_in(SAMPLES / "README.md")
    in_fixtures_readme = names_in(FIXTURES / "README.md")
    assert on_disk == tested
    assert in_script == on_disk
    assert in_readme == on_disk
    assert in_fixtures_readme == on_disk
