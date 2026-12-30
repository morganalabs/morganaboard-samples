"""feed-stdin.py: the command, the scrubbed environment, no shell, and the limits."""

import json
import os
import sys
import threading
import time

import pytest
from procs import run_argv
from sample_helpers import FIXTURES, case_line, load_script, make_case, script_path
from sdk_contract import check_completed

feed = load_script("feed-stdin")
AGENT = f"{sys.executable} {FIXTURES / 'fake_cli_agent.py'} stdin"


def run(cmd, lines, *flags, env=None, timeout=60):
    done = run_argv(
        [sys.executable, str(script_path("feed-stdin")), "--cmd", cmd, *flags],
        input="\n".join(lines) + "\n",
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )
    out = [json.loads(x) for x in done.stdout.splitlines() if x.strip()]
    for item in out:
        check_completed(item)  # Every line the script prints is what the SDK declares.
    return done, out


def test_success_failure_and_unknown_fields():
    lines = [
        json.dumps({**json.loads(case_line("hello", case_id="c1")), "future_field": [1]}),
        case_line("boom", case_id="c2"),
    ]
    done, out = run(AGENT, lines)
    ok, bad = out
    assert ok["example"]["outputs"]["response"] == "echo: hello\n" and ok["failed"] is False
    assert ok["future_field"] == [1]
    assert bad["failed"] is True and "code 3" in bad["error"] and "outputs" not in bad["example"]


def test_timeout_kills_the_command():
    done, out = run(AGENT, [case_line("slow")], "--timeout", "2")
    assert out[0]["failed"] is True and "timed out" in out[0]["error"]


def test_no_shell_so_metacharacters_are_plain_arguments(tmp_path):
    marker = tmp_path / "pwned"
    done, out = run(f"{sys.executable} -c 'import sys' ; touch {marker}", [case_line("x")])
    assert not marker.exists()


def test_a_quoted_argument_keeps_its_space(tmp_path):
    agent = tmp_path / "agent.py"
    agent.write_text("import sys\nsys.stdin.read()\nsys.stdout.write('|'.join(sys.argv[1:]))\n")
    done, out = run(f'{sys.executable} {agent} --name "two words"', [case_line("x")])
    assert out[0]["example"]["outputs"]["response"] == "--name|two words"


def test_empty_output_is_a_failure():
    done, out = run(f"{sys.executable} -c 'import sys; sys.stdin.read()'", [case_line("x")])
    assert out[0]["failed"] is True and "wrote no message" in out[0]["error"]


@pytest.mark.parametrize("written", ["answer\n", "answer\r\n\n", "  \tindented", "one\n\n\ttwo  \n", " \n", " \t \n\t"])
def test_the_answer_is_passed_on_unchanged(tmp_path, written):
    agent = tmp_path / "agent.py"
    agent.write_text(f"import sys\nsys.stdin.read()\nsys.stdout.buffer.write({written.encode()!r})\n")
    done, out = run(f"{sys.executable} {agent}", [case_line("x")])
    assert out[0]["failed"] is False and out[0]["example"]["outputs"]["response"] == written


@pytest.mark.parametrize("written", ["\n", "\r\n\n"])
def test_only_line_breaks_is_a_failure(tmp_path, written):
    agent = tmp_path / "agent.py"
    agent.write_text(f"import sys\nsys.stdin.read()\nsys.stdout.buffer.write({written.encode()!r})\n")
    done, out = run(f"{sys.executable} {agent}", [case_line("x")])
    assert out[0]["failed"] is True and "wrote no message" in out[0]["error"]


def test_output_over_the_limit_is_a_failure():
    code = "import sys; sys.stdin.read(); sys.stdout.write('x' * 2_000_000)"
    done, out = run(f'{sys.executable} -c "{code}"', [case_line("x")])
    assert out[0]["failed"] is True and "more than" in out[0]["error"]


def test_error_text_holds_no_command_output():
    code = "import sys; sys.stdin.read(); print('SECRET-OUT'); sys.stderr.write('SECRET-ERR'); sys.exit(4)"
    done, out = run(f'{sys.executable} -c "{code}"', [case_line("x")])
    assert "SECRET" not in out[0]["error"] + done.stderr + json.dumps(out[0].get("example"))


ENV_CODE = "import os,sys,json; sys.stdin.read(); print(json.dumps(sorted(os.environ)))"


def test_environment_is_scrubbed_and_pass_env_is_explicit():
    env = {**os.environ, "SOME_API_KEY": "k1", "MB_TOKEN": "mbt", "AGENT_KEY": "ak"}
    done, out = run(f"{sys.executable} -c '{ENV_CODE}'", [case_line("x")], "--pass-env", "AGENT_KEY", env=env)
    names = json.loads(out[0]["example"]["outputs"]["response"])
    assert "AGENT_KEY" in names and "SOME_API_KEY" not in names and "MB_TOKEN" not in names


@pytest.mark.parametrize("name", ["MB_TOKEN", "mb_secret", "bad name", "1X"])
def test_pass_env_refuses_mb_and_bad_names(name):
    done, _ = run(AGENT, [], "--pass-env", name)
    assert done.returncode == 2
    assert ("MB_TOKEN is your MorganaBoard token" in done.stderr) == name.upper().startswith("MB_")


def test_bad_flags_exit_2():
    for flags in (["--timeout", "0"], ["--concurrency", "17"]):
        done, _ = run(AGENT, [], *flags)
        assert done.returncode == 2


def test_command_that_cannot_start_is_a_failure_with_the_class_only():
    done, out = run("/no/such/program-xyz", [case_line("x")])
    assert out[0]["failed"] is True and "could not start" in out[0]["error"]


def test_bad_lines_are_skipped():
    done, out = run(AGENT, ["{bad", case_line("hi", case_id="ok")])
    assert [o["id"] for o in out] == ["ok"] and done.returncode == 1


@pytest.mark.parametrize(
    "example", [None, "x", [], {}, {"inputs": None}, {"inputs": []}, {"inputs": {}}, {"inputs": {"messages": "hi"}}]
)
def test_a_case_without_a_message_list_is_refused(example):
    with pytest.raises(ValueError, match="no example.inputs.messages list"):
        feed.parse_case(json.dumps({**make_case(), "example": example}))


MARKER_NAMES = ["MORGANABOARD_BENCHMARK_EXAMPLE_ID", "OTEL_RESOURCE_ATTRIBUTES", "TRACEPARENT", "TRACESTATE"]
PRINT_MARKER = f"import os,sys,json; sys.stdin.read(); print(json.dumps([os.environ.get(n) for n in {MARKER_NAMES}]))"


def test_the_command_gets_the_benchmark_mark(tmp_path):
    agent = tmp_path / "agent.py"
    agent.write_text(PRINT_MARKER)
    shell = {"OTEL_RESOURCE_ATTRIBUTES": "team=a", "TRACEPARENT": "from-the-shell", "TRACESTATE": "from-the-shell"}
    env = {**os.environ, **shell}
    done, out = run(
        f"{sys.executable} {agent}",
        [case_line("x")],
        "--pass-env",
        "OTEL_RESOURCE_ATTRIBUTES",
        "--pass-env",
        "TRACEPARENT",
        env=env,
    )
    example_id, attributes, traceparent, tracestate = json.loads(out[0]["example"]["outputs"]["response"])
    assert example_id == "ab12cd34"
    assert attributes == "team=a,mb.benchmark_example_id=ab12cd34"
    assert traceparent == "from-the-shell"  # Passed by name: the script does not set it.
    assert tracestate is None  # Not passed by name, and the script does not set it.


# An agent with a plain OpenTelemetry SDK setup and no code for the mark. It sends one model call span.
SDK_AGENT = """
import http.client, sys
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult

class Post(SpanExporter):
    def export(self, spans):
        conn = http.client.HTTPConnection("127.0.0.1", int(sys.argv[1]), timeout=10)
        conn.request("POST", "/v1/traces", encode_spans(spans).SerializeToString(),
                     {"Content-Type": "application/x-protobuf"})
        conn.getresponse()
        return SpanExportResult.SUCCESS

question = sys.stdin.read()
provider = TracerProvider()
provider.add_span_processor(SimpleSpanProcessor(Post()))
with provider.get_tracer("agent").start_as_current_span("chat") as span:
    span.set_attribute("gen_ai.input.messages", '[{"role": "user", "content": "q"}]')
print("answer")
"""


def test_capture_otlp_drops_the_spans_of_a_command_with_a_plain_sdk(tmp_path):
    otlp = load_script("capture-otlp")
    server = otlp.make_server("127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    agent = tmp_path / "agent.py"
    agent.write_text(SDK_AGENT)
    command = f"{sys.executable} {agent} {server.server_address[1]}"
    try:
        run_argv([*command.split()], input="real question", capture_output=True, text=True, timeout=60)
        assert len(otlp.traces) == 1 and otlp.stats["benchmark_traces_dropped"] == 0  # Without the mark: kept.
        otlp.traces.clear()
        done, out = run(command, [case_line("x")])
        assert out[0]["example"]["outputs"]["response"] == "answer\n"
        assert otlp.stats["benchmark_traces_dropped"] == 1 and otlp.traces == {}
    finally:
        server.shutdown()
        server.server_close()


def python_agent(tmp_path, code):
    agent = tmp_path / "agent.py"
    agent.write_text(code)
    return f"{sys.executable} {agent}"


def test_a_command_with_a_fully_buffered_stdout_that_exits_is_read(tmp_path):
    # Python block-buffers stdout on a pipe. Nothing is flushed until the program ends.
    code = "import sys, time\nsys.stdin.read()\nsys.stdout.write('buffered')\ntime.sleep(0.5)\n"
    done, out = run(python_agent(tmp_path, code), [case_line("x")])
    assert out[0]["example"]["outputs"]["response"] == "buffered"


def test_a_command_killed_by_the_timeout_loses_its_unflushed_output_and_fails(tmp_path):
    code = "import sys, time\nsys.stdin.read()\nsys.stdout.write('never flushed')\ntime.sleep(30)\n"
    done, out = run(python_agent(tmp_path, code), [case_line("x")], "--timeout", "2")
    assert out[0]["failed"] is True and "timed out" in out[0]["error"] and "outputs" not in out[0]["example"]


def test_a_background_program_that_holds_stdout_does_not_fail_the_command(tmp_path):
    code = "import subprocess, sys\nsys.stdin.read()\nprint('answer', flush=True)\nsubprocess.Popen(['sleep', '30'])\n"
    started = time.monotonic()
    done, out = run(python_agent(tmp_path, code), [case_line("x")], "--timeout", "20")
    assert out[0]["failed"] is False, out[0].get("error")
    assert out[0]["example"]["outputs"]["response"] == "answer\n" and time.monotonic() - started < 15


def test_a_background_program_in_its_own_session_fails_clearly_and_does_not_hang(tmp_path):
    code = (
        "import subprocess, sys\nsys.stdin.read()\nprint('answer', flush=True)\n"
        "subprocess.Popen(['sleep', '8'], start_new_session=True)\n"
    )
    started = time.monotonic()
    done, out = run(python_agent(tmp_path, code), [case_line("x")], "--timeout", "20")
    assert out[0]["failed"] is True and "still holds its output" in out[0]["error"]
    assert time.monotonic() - started < 7


def test_output_that_a_helper_writes_just_after_the_command_ends_is_kept(tmp_path):
    code = (
        "import subprocess, sys\nsys.stdin.read()\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(0.3); print(\"late\")'])\n"
    )
    done, out = run(python_agent(tmp_path, code), [case_line("x")])
    assert out[0]["example"]["outputs"]["response"] == "late\n"


def test_a_large_message_and_a_large_output_written_first_do_not_deadlock(tmp_path):
    # The command writes 300 KB before it reads 300 KB: both are over the size of a pipe buffer.
    write = "sys.stdout.write('o' * 300_000)\nsys.stdout.flush()\n"
    code = f"import sys\n{write}sys.stdout.write(str(len(sys.stdin.read())))\n"
    done, out = run(python_agent(tmp_path, code), [case_line("m" * 300_000)], "--timeout", "30")
    assert out[0]["example"]["outputs"]["response"] == "o" * 300_000 + "300000"


def test_a_command_that_never_reads_a_large_message_is_fine(tmp_path):
    done, out = run(python_agent(tmp_path, "print('did not read')\n"), [case_line("m" * 300_000)])
    assert out[0]["example"]["outputs"]["response"] == "did not read\n" and done.stderr == ""
