"""capture-jsonl.py: log lines in, sample lines out."""

import json
import sys
from typing import Any

import pytest
from procs import run_argv
from sample_helpers import script_path
from sdk_contract import check_captured


def run(lines, *flags):
    done = run_argv(
        [sys.executable, str(script_path("capture-jsonl")), *flags],
        input="\n".join(lines) + "\n",
        capture_output=True,
        text=True,
        timeout=60,
    )
    out = [json.loads(x) for x in done.stdout.splitlines() if x.strip()]
    for sample in out:
        check_captured(sample)  # Every line the script prints is a captured sample the SDK accepts.
    return done, out


def log(user: Any = "hi", agent: Any = "hello", time: Any = "2026-01-01T10:00:00+02:00", **extra):
    return json.dumps({"user": user, "agent": agent, "time": time, **extra})


def test_sample_shape_and_utc_time():
    done, out = run([log()])
    assert done.returncode == 0
    assert out[0] == {
        "inputs": {"messages": [{"role": "user", "content": "hi"}]},
        "outputs": {"response": "hello", "environment": {"user_time": "2026-01-01T08:00:00Z"}},
    }


def test_unix_time_and_id_field_and_renamed_fields():
    line = json.dumps({"q": "hi", "a": "yo", "t": 1_700_000_000, "rid": 7})
    done, out = run([line], "--user-field", "q", "--agent-field", "a", "--time-field", "t", "--id-field", "rid")
    assert out[0]["id"] == "7" and out[0]["outputs"]["environment"]["user_time"] == "2023-11-14T22:13:20Z"


@pytest.mark.parametrize(
    "bad",
    [
        log(time="2026-01-01T10:00:00"),  # No offset.
        log(user=""),
        log(agent=5),
        log(time=True),
        log(time=10**12),
        "{not json",
        json.dumps([1]),
    ],
)
def test_bad_lines_are_skipped_with_a_reason_and_no_content(bad):
    done, out = run([bad, log(user="good")])
    assert [o["inputs"]["messages"][0]["content"] for o in out] == ["good"]
    assert done.returncode == 1 and "skipped input line 1" in done.stderr


def test_skip_if_drops_a_line_and_counts_it():
    done, out = run([log(skip=True), log(user="keep")], "--skip-if", "skip")
    assert len(out) == 1 and out[0]["inputs"]["messages"][0]["content"] == "keep"
    assert done.returncode == 0 and "left out" in done.stderr


def test_a_line_over_one_mebibyte_is_refused():
    done, out = run([log(agent="x" * (1024 * 1024 + 10)), log(user="ok")])
    assert len(out) == 1 and done.returncode == 1


@pytest.mark.parametrize(
    "written",
    [
        "2026-01-01T10:00:00Z",
        "2026-01-01t10:00:00z",
        "2026-01-01 12:00:00+02:00",
        "2026-01-01T12:00:00+0200",
        "2026-01-01T12:00:00+02",
        "2026-01-01T05:00:00-0500",
        "2026-01-01T10:00:00.5Z",
        "2026-01-01T10:00:00.12+00:00",
        "2026-01-01T10:00:00,123Z",
        "2026-01-01T10:00:00.123456789Z",
        "2026-01-01T10:00Z",
    ],
)
def test_iso_time_forms_that_python_3_10_does_not_read(written):
    done, out = run([log(time=written)])
    assert done.returncode == 0, done.stderr
    assert out[0]["outputs"]["environment"]["user_time"] == "2026-01-01T10:00:00Z"


@pytest.mark.parametrize("written", ["2026-01-01", "2026-01-01T10:00:00.5", "2026-13-01T10:00:00Z", "10:00:00Z", "x"])
def test_times_that_are_still_refused(written):
    done, out = run([log(time=written)])
    assert out == [] and done.returncode == 1
