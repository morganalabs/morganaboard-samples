"""feed-http.py: the request, the marker, the limits and the error text."""

import json
import socket
import sys
import threading
import time

import pytest
from procs import run_argv
from sample_helpers import case_line, load_script, make_case, script_path
from sdk_contract import check_completed

feed = load_script("feed-http")


def run(url, lines, *flags, env=None, timeout=60):
    done = run_argv(
        [sys.executable, str(script_path("feed-http")), "--url", url, *flags],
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


def test_round_trip_keeps_unknown_fields_and_adds_the_reply(agent_server):
    server = agent_server()
    line = json.dumps({**make_case(), "future_field": {"keep": ["me"]}})
    done, out = run(server.url, [line])
    assert done.returncode == 0
    assert out[0]["future_field"] == {"keep": ["me"]}
    assert out[0]["id"] == "ab12cd34"
    outputs = out[0]["example"]["outputs"]
    assert outputs["response"] == "echo: How do I refund?"
    assert outputs["environment"]["user_time"].endswith("Z")
    assert out[0]["failed"] is False
    assert isinstance(out[0]["duration_ms"], int) and out[0]["duration_ms"] >= 0


def test_every_request_carries_the_marker(agent_server):
    server = agent_server()
    run(server.url, [case_line()], "--header", "traceparent: 00-" + "1" * 32 + "-" + "2" * 16 + "-00")
    headers = server.requests[0]["headers"]
    trace_id, span_id, flags = headers["traceparent"].split("-")[1:]
    assert flags == "01" and len(trace_id) == 32 and len(span_id) == 16 and set(trace_id) != {"0"}
    assert headers["tracestate"].startswith("mb=")
    assert headers["x-morganaboard-benchmark-example-id"] == "ab12cd34"
    assert headers["traceparent"].split("-")[1] != "1" * 32  # The marker wins over a user header.


def test_a_user_header_in_another_letter_case_does_not_double_the_marker(agent_server):
    server = agent_server()
    spoofed = "00-" + "1" * 32 + "-" + "2" * 16 + "-00"
    flags = ["--header", f"Traceparent: {spoofed}", "--header", "TraceState: other=1"]
    flags += ["--header", "x-morganaboard-benchmark-example-id: other", "--header", "X-Team: a"]
    run(server.url, [case_line()], *flags)
    sent = {}
    for name, value in server.requests[0]["raw_headers"]:
        sent.setdefault(name.lower(), []).append(value)
    assert len(sent["traceparent"]) == 1 and sent["traceparent"][0].endswith("-01")
    assert sent["traceparent"][0].split("-")[1] != "1" * 32
    assert sent["tracestate"] == ["mb=ab12cd34"]
    assert sent["x-morganaboard-benchmark-example-id"] == ["ab12cd34"]
    assert sent["x-team"] == ["a"]  # Other headers are sent.


def test_a_bad_id_is_refused_before_a_header_is_built(agent_server):
    server = agent_server()
    done, out = run(server.url, [case_line(case_id="a\r\nX-Evil: 1")])
    assert out == [] and server.requests == [] and done.returncode == 1
    assert "skipped input line 1" in done.stderr


def test_no_redirect_is_followed(agent_server):
    target = agent_server()
    redirecting = agent_server(lambda info: (302, {"Location": target.url}, b""))
    done, out = run(redirecting.url, [case_line()])
    assert out[0]["failed"] is True and "HTTP 302" in out[0]["error"]
    assert target.requests == []


def test_error_text_never_holds_the_reply_body(agent_server):
    server = agent_server(lambda info: (500, {}, b"SECRET-BODY customer data"))
    done, out = run(server.url, [case_line()])
    assert out[0]["failed"] is True
    assert "SECRET-BODY" not in out[0]["error"] and "SECRET-BODY" not in done.stderr
    assert "outputs" not in out[0]["example"]


def test_a_reply_over_the_limit_is_an_error(agent_server, monkeypatch):
    server = agent_server(lambda info: (200, {}, b'{"reply": "' + b"x" * 5000 + b'"}'))
    code = (
        "import runpy,sys;sys.argv=['feed-http.py','--url',sys.argv[1]];"
        "m=runpy.run_path(%r,run_name='not_main');m['MAX_REPLY_BYTES']=1000;"
        "m['call_agent'].__globals__['MAX_REPLY_BYTES']=1000;sys.exit(m['main']())" % str(script_path("feed-http"))
    )
    done = run_argv(
        [sys.executable, "-c", code, server.url], input=case_line() + "\n", capture_output=True, text=True, timeout=60
    )
    out = json.loads(done.stdout)
    assert out["failed"] is True and "too large" in out["error"]


@pytest.mark.parametrize("reply", [b"not json", b'{"other": 1}', b'{"reply": 5}', b'{"reply": ""}'])
def test_bad_replies_are_failures_without_content(agent_server, reply):
    server = agent_server(lambda info: (200, {}, reply))
    done, out = run(server.url, [case_line()])
    assert out[0]["failed"] is True and reply.decode() not in out[0]["error"]


def test_bad_lines_are_skipped_and_the_rest_continue(agent_server):
    server = agent_server()
    done, out = run(server.url, ["{not json", "", case_line(case_id="ok1")])
    assert [o["id"] for o in out] == ["ok1"] and done.returncode == 1
    assert "skipped input line 1" in done.stderr


def test_body_template_keeps_types_and_openai_shape(agent_server):
    server = agent_server(lambda info: (200, {}, json.dumps({"choices": [{"message": {"content": "hi"}}]}).encode()))
    body = '{"model": "m", "messages": "{{messages}}", "n": "{{benchmark_example_id}}"}'
    done, out = run(server.url, [case_line()], "--body", body, "--reply-path", "choices.0.message.content")
    sent = json.loads(server.requests[0]["body"])
    assert isinstance(sent["messages"], list) and sent["n"] == "ab12cd34"
    assert out[0]["example"]["outputs"]["response"] == "hi"


def test_bearer_goes_in_the_header_and_never_in_output(agent_server, monkeypatch):
    server = agent_server()
    monkeypatch.setenv("TEST_FEED_TOKEN", "s3cr3t-token")
    import os

    done, out = run(server.url, [case_line()], "--bearer-env", "TEST_FEED_TOKEN", env=dict(os.environ))
    assert server.requests[0]["headers"]["authorization"] == "Bearer s3cr3t-token"
    assert "s3cr3t-token" not in done.stdout + done.stderr


@pytest.mark.parametrize(
    "flags",
    [
        ["--header", "Bad\r\nName: x"],
        ["--header", "X: a\r\nEvil: 1"],
        ["--timeout", "0"],
        ["--concurrency", "99"],
        ["--body", "{not json"],
        ["--body", '{"a": "{{nope}}"}'],
        ["--bearer-env", "TEST_UNSET_FEED_TOKEN"],
    ],
)
def test_bad_flags_exit_2(flags):
    done, _ = run("http://127.0.0.1:1/chat", [], *flags)
    assert done.returncode == 2


def test_bad_url_exits_2():
    for url in ("ftp://x/y", "http:///nohost", "not a url"):
        done, _ = run(url, [])
        assert done.returncode == 2


def test_unit_pieces():
    assert feed.pick({"a": [{"b": "x"}]}, "a.0.b") == "x"
    with pytest.raises(KeyError):
        feed.pick({"a": 1}, "a.b")
    assert feed.fill({"k": "{{m}}", "s": "a {{m}}"}, {"m": [1]}) == {"k": [1], "s": "a [1]"}
    for _ in range(50):
        h = feed.marker_headers("id1")
        assert h["tracestate"] == "mb=id1"
        _, trace_id, span_id, _ = h["traceparent"].split("-")
        assert (len(trace_id), len(span_id)) == (32, 16) and int(trace_id, 16) and int(span_id, 16)


@pytest.mark.parametrize("text", ["  \tspaced \n\n", " \n "])
def test_the_agent_message_is_kept_as_sent(agent_server, text):
    server = agent_server(lambda info: (200, {}, json.dumps({"reply": text}).encode()))
    done = run_argv(
        [sys.executable, str(script_path("feed-http")), "--url", server.url],
        input=case_line() + "\n",
        capture_output=True,
        text=True,
        timeout=60,
    )
    out = json.loads(done.stdout)
    assert out["failed"] is False and out["example"]["outputs"]["response"] == text


@pytest.mark.parametrize(
    "example", [None, "x", [], {}, {"inputs": None}, {"inputs": []}, {"inputs": {}}, {"inputs": {"messages": "hi"}}]
)
def test_a_case_without_a_message_list_is_refused(example):
    with pytest.raises(ValueError, match="no example.inputs.messages list"):
        feed.parse_case(json.dumps({**make_case(), "example": example}))


# `.invalid` never resolves, and these tests only parse the flags: no token leaves the test.
REMOTE = "http://agent.invalid/chat"
CREDENTIALS = [
    ["--bearer-env", "TEST_FEED_TOKEN"],
    ["--header", "Authorization: Basic eA=="],
    ["--header", "X-API-Key: k"],
    ["--header", "Cookie: a=b"],
]


@pytest.mark.parametrize("flags", CREDENTIALS)
def test_a_credential_over_plain_http_to_another_machine_needs_insecure(flags, monkeypatch, capsys):
    monkeypatch.setenv("TEST_FEED_TOKEN", "s3cr3t-token")
    with pytest.raises(SystemExit) as stop:
        feed.parse_args(["--url", REMOTE, *flags])
    err = capsys.readouterr().err
    assert stop.value.code == 2 and "refusing" in err and "--insecure" in err and "s3cr3t-token" not in err
    assert feed.parse_args(["--url", REMOTE, *flags, "--insecure"]).insecure
    err = capsys.readouterr().err
    assert "WARNING" in err and "s3cr3t-token" not in err


@pytest.mark.parametrize(
    "url",
    [
        "https://agent.invalid/chat",
        "http://localhost:1/c",
        "http://LOCALHOST./c",
        "http://127.0.0.2/c",
        "http://[::1]:1/c",
    ],
)
def test_a_credential_over_https_or_to_this_machine_is_allowed(url, monkeypatch, capsys):
    monkeypatch.setenv("TEST_FEED_TOKEN", "s3cr3t-token")
    feed.parse_args(["--url", url, "--bearer-env", "TEST_FEED_TOKEN"])
    assert capsys.readouterr().err == ""


def test_plain_http_with_no_credential_is_allowed(capsys):
    feed.parse_args(["--url", REMOTE, "--header", "X-Request-Source: test"])
    assert capsys.readouterr().err == ""


def test_a_list_inside_a_longer_text_is_put_in_as_json():
    messages = [{"role": "user", "content": "caf\u00e9"}]
    filled = feed.fill(
        {"p": "History: {{messages}}", "q": "Q: {{last_user_message}}"},
        {"messages": messages, "last_user_message": "hi"},
    )
    assert json.loads(filled["p"].removeprefix("History: ")) == messages and "caf\u00e9" in filled["p"]
    assert filled["q"] == "Q: hi"


@pytest.mark.parametrize(
    "head", [b"HTTP/1.0 200 OK\r\nContent-Length: 500\r\n\r\n", b"HTTP/1.0 200 OK\r\n\r\n", b"HTTP/1.0 "]
)
def test_a_reply_that_trickles_is_ended_by_the_timeout(head):
    """Each byte arrives well within the timeout, so only a deadline for the whole request ends it."""
    listener = socket.create_server(("127.0.0.1", 0))

    def trickle():
        conn, _ = listener.accept()
        with conn:
            conn.recv(65536)
            try:
                conn.sendall(head)
                for _ in range(100):
                    time.sleep(0.2)
                    conn.sendall(b" ")
            except OSError:
                pass

    threading.Thread(target=trickle, daemon=True).start()
    started = time.monotonic()
    done, out = run(f"http://127.0.0.1:{listener.getsockname()[1]}/chat", [case_line()], "--timeout", "1")
    listener.close()
    assert time.monotonic() - started < 10
    assert out[0]["failed"] is True and out[0]["error"] == "no reply after 1 seconds"
