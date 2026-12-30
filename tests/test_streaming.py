"""A pipe must not hold lines back: `mb monitor run --pull` never ends, and each answer must leave at once."""

import http.client
import json
import os
import queue
import socket
import subprocess
import sys
import threading

import pytest
from otlp_helpers import export, genai_call
from procs import popen_argv
from sample_helpers import FIXTURES, case_line, script_path

WAIT_SECONDS = 20  # Far more than one line needs. A line that is held back never comes while stdin is open.


@pytest.fixture
def start():
    """Start a script with real pipes. Return the process and a queue of the lines on its stdout."""
    started = []

    def make(name, *flags):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}  # It would hide a missing flush.
        proc = popen_argv(
            [sys.executable, str(script_path(name)), *flags],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        lines: queue.Queue[str] = queue.Queue()
        threading.Thread(target=lambda: [lines.put(line) for line in proc.stdout], daemon=True).start()  # type: ignore[union-attr]
        started.append(proc)
        return proc, lines

    yield make
    for proc in started:
        proc.kill()
        proc.wait()


def send(proc, line):
    proc.stdin.write(line + "\n")
    proc.stdin.flush()  # stdin stays open: there is no end of input.


def answer(lines):
    return json.loads(lines.get(timeout=WAIT_SECONDS))


def check_feed(proc, lines):
    send(proc, case_line("hello", case_id="c1"))
    first = answer(lines)  # Line 2 is not written yet.
    assert first["id"] == "c1" and first["failed"] is False
    send(proc, case_line("boom", case_id="c2"))
    second = answer(lines)
    assert second["id"] == "c2" and second["failed"] is True
    assert proc.poll() is None


def test_feed_stdin_answers_each_line_while_stdin_stays_open(start):
    check_feed(*start("feed-stdin", "--cmd", f"{sys.executable} {FIXTURES / 'fake_cli_agent.py'} stdin"))


def test_feed_http_answers_each_line_while_stdin_stays_open(start, agent_server):
    def agent(info):
        if json.loads(info["body"])["message"] == "boom":
            return 500, {}, b""
        return 200, {}, b'{"reply": "ok"}'

    check_feed(*start("feed-http", "--url", agent_server(agent).url))


def test_capture_jsonl_writes_each_sample_while_stdin_stays_open(start):
    proc, lines = start("capture-jsonl")
    for user in ("one", "two"):
        send(proc, json.dumps({"user": user, "agent": "a", "time": "2026-01-01T10:00:00Z"}))
        assert answer(lines)["inputs"]["messages"][0]["content"] == user
    assert proc.poll() is None


def test_capture_otlp_writes_a_sample_while_it_runs(start):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    proc, lines = start("capture-otlp", "--port", str(port), "--quiet-seconds", "0.1")
    while "listening on" not in (line := proc.stderr.readline()):
        assert line, "capture-otlp did not start"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    body = export({"attributes": genai_call("q", "r")})
    conn.request("POST", "/v1/traces", body, {"Content-Type": "application/x-protobuf"})
    assert conn.getresponse().status == 200
    conn.close()
    assert answer(lines)["outputs"]["response"] == "r"
    assert proc.poll() is None
