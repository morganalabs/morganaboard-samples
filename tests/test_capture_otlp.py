"""capture-otlp.py: the mapping, the buffer, the marker rules, hostile input and the HTTP receiver."""

import gzip
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from otlp_helpers import TRACE_A, TRACE_B, add_span, export, genai_call, gz, oi_call
from procs import popen_argv
from sample_helpers import script_path
from sdk_contract import check_captured


def decode(cap, body, encoding=None):
    return cap.decode(body, encoding)


def feed(cap, body):
    spans, invalid, marked = decode(cap, body)
    cap.stats["invalid_spans"] += invalid
    cap.ingest(spans, marked)


def root_call(trace=TRACE_A, user="QQuserQQ", reply: str | None = "QQreplyQQ", **kw):
    return {"trace_id": trace, "attributes": genai_call(user, reply), **kw}


# ---- mapping ----


def test_genai_mapping_and_time(cap):
    feed(cap, export(root_call()))
    cap.clock[0] += 11
    cap.tick()
    sample = cap.printed[0]
    assert sample["id"] == TRACE_A
    assert sample["inputs"]["messages"] == [{"role": "user", "content": "QQuserQQ"}]  # System message left out.
    assert sample["outputs"]["response"] == "QQreplyQQ"
    assert sample["outputs"]["environment"]["user_time"] == "2023-11-14T22:13:20Z"


def test_openinference_mapping_and_value_fallback(cap):
    feed(cap, export({"trace_id": TRACE_A, "attributes": oi_call("q1", "a1")}))
    fallback = {"openinference.span.kind": "LLM", "input.value": "q2", "output.value": "a2"}
    feed(cap, export({"trace_id": TRACE_B, "attributes": fallback}))
    cap.clock[0] += 11
    cap.tick()
    by_id = {s["id"]: s for s in cap.printed}
    assert by_id[TRACE_A]["outputs"]["response"] == "a1"
    assert by_id[TRACE_B]["inputs"]["messages"][0]["content"] == "q2"
    json_value = {"openinference.span.kind": "LLM", "input.value": "{}", "input.mime_type": "application/json"}
    assert cap.read_llm_call(SimpleNamespace(attrs=json_value)) == ([], [])


def test_openinference_contents_parts(cap):
    a = {
        "openinference.span.kind": "LLM",
        "llm.input_messages.0.message.role": "user",
        "llm.input_messages.0.message.contents.0.message_content.type": "text",
        "llm.input_messages.0.message.contents.0.message_content.text": "from parts",
    }
    assert cap.read_llm_call(SimpleNamespace(attrs=a)) == ([("user", "from parts")], [])


def test_earliest_call_gives_the_user_message_and_latest_ending_gives_the_reply(cap):
    spans = [
        root_call(span_id="0000000000000001", start=0, end=10, attributes={}),
        {
            "span_id": "0000000000000002",
            "parent": "0000000000000001",
            "start": 1,
            "end": 2,
            "attributes": genai_call("first question", "tool plan"),
        },
        {
            "span_id": "0000000000000003",
            "parent": "0000000000000001",
            "start": 5,
            "end": 9,
            "attributes": genai_call("later internal prompt", "final reply"),
        },
    ]
    for s in spans:
        s.setdefault("trace_id", TRACE_A)
    feed(cap, export(*spans))
    cap.clock[0] += 11
    cap.tick()
    assert cap.printed[0]["inputs"]["messages"][-1]["content"] == "first question"
    assert cap.printed[0]["outputs"]["response"] == "final reply"


def test_a_printed_sample_passes_the_capture_rules(cap):
    from test_scripts import accepted_by_capture

    feed(cap, export(root_call()))
    cap.clock[0] += 11
    cap.tick()
    assert accepted_by_capture(json.dumps(cap.printed[0]))
    assert cap.printed[0]["outputs"]["response"] == "QQreplyQQ"


def test_no_reply_gives_an_empty_response_and_noise_and_unmapped_are_counted(cap):
    feed(cap, export(root_call(reply=None)))
    feed(cap, export({"trace_id": TRACE_B, "attributes": {"http.method": "GET"}}))
    c = "c" * 32
    feed(cap, export({"trace_id": c, "attributes": genai_call("", "x", system="s")}))
    cap.clock[0] += 11
    cap.tick()
    assert [s["outputs"]["response"] for s in cap.printed] == [""]
    assert cap.stats["noise_traces"] == 1 and cap.stats["unmapped_traces"] == 1


# ---- marker ----


@pytest.mark.parametrize(
    ("state", "marked"),
    [("mb=abc", True), ("vendor=1,mb=x", True), (" mb = x ", True), ("xmb=1", False), ("mbx=1", False), ("", False)],
)
def test_tracestate_key_rule(cap, state, marked):
    assert cap.is_benchmark(state, {}) is marked


def test_attribute_markers(cap):
    assert cap.is_benchmark("", {"http.request.header.x_morganaboard_benchmark_example_id": "e1"})
    assert cap.is_benchmark("", {"mb.benchmark_example_id": "e1"})
    assert not cap.is_benchmark("", {"mb.benchmark_example_id": ""})


def test_marker_on_a_non_root_span_drops_the_whole_trace(cap):
    spans = [
        root_call(attributes=genai_call("hi", "yo")),
        {"trace_id": TRACE_A, "span_id": "0000000000000002", "parent": "0000000000000001", "trace_state": "mb=1"},
    ]
    feed(cap, export(*spans))
    cap.clock[0] += 50
    cap.tick()
    cap.close()
    assert cap.printed == [] and cap.stats["benchmark_traces_dropped"] == 1


def test_late_marked_span_after_print_is_a_reported_leak(cap, capsys):
    feed(cap, export(root_call()))
    cap.clock[0] += 11
    cap.tick()
    assert len(cap.printed) == 1
    feed(cap, export({"trace_id": TRACE_A, "span_id": "0000000000000009", "trace_state": "mb=1"}))
    err = capsys.readouterr().err
    assert "LEAK" in err and TRACE_A in err and "QQuserQQ" not in err
    assert cap.stats["benchmark_leaked"] == 1
    feed(cap, export({"trace_id": TRACE_A, "span_id": "000000000000000a", "trace_state": "mb=1"}))
    assert cap.stats["benchmark_leaked"] == 1  # Reported once.


def test_late_spans_never_start_a_sample(cap):
    feed(cap, export(root_call()))
    cap.clock[0] += 11
    cap.tick()
    feed(cap, export(root_call(span_id="0000000000000007")))
    cap.clock[0] += 50
    cap.tick()
    assert len(cap.printed) == 1


def test_marker_before_any_unmarked_span_blocks_later_spans(cap):
    feed(
        cap,
        export(
            {"trace_id": TRACE_A, "span_id": "0000000000000002", "parent": "0000000000000001", "trace_state": "mb=1"}
        ),
    )
    feed(cap, export(root_call()))
    cap.clock[0] += 50
    cap.tick()
    assert cap.printed == []


# ---- flush rules ----


def test_flush_waits_for_the_root_and_the_quiet_time(cap):
    child = {
        "trace_id": TRACE_A,
        "span_id": "0000000000000002",
        "parent": "0000000000000001",
        "attributes": genai_call("hi", "yo"),
    }
    feed(cap, export(child))
    cap.clock[0] += 11
    cap.tick()
    assert cap.printed == []  # No root yet.
    feed(cap, export({"trace_id": TRACE_A, "span_id": "0000000000000001"}))
    cap.clock[0] += 5
    cap.tick()
    assert cap.printed == []  # Not quiet yet.
    cap.clock[0] += 6
    cap.tick()
    assert len(cap.printed) == 1


def test_a_trace_without_a_root_is_flushed_at_max_age(cap):
    child = {
        "trace_id": TRACE_A,
        "span_id": "0000000000000002",
        "parent": "0000000000000001",
        "attributes": genai_call("hi", "yo"),
    }
    feed(cap, export(child))
    cap.clock[0] += cap.MAX_TRACE_SECONDS + 1
    cap.tick()
    assert len(cap.printed) == 1


def test_shutdown_prints_ended_roots_and_counts_the_rest(cap):
    feed(cap, export(root_call()))
    feed(
        cap,
        export(
            {
                "trace_id": TRACE_B,
                "span_id": "0000000000000002",
                "parent": "0000000000000001",
                "attributes": genai_call("x", "y"),
            }
        ),
    )
    cap.close()
    assert [s["id"] for s in cap.printed] == [TRACE_A] and cap.stats["incomplete_dropped"] == 1


def test_overflow_drops_the_oldest_and_remembers_it(cap, monkeypatch):
    monkeypatch.setattr(cap, "MAX_TRACES", 2)
    for i in range(3):
        feed(cap, export(root_call(trace=f"{i + 1:032x}")))
    assert cap.stats["overflow_dropped"] == 1 and len(cap.traces) == 2
    feed(cap, export(root_call(trace=f"{1:032x}", span_id="0000000000000005")))  # A late span of the dropped trace.
    assert f"{1:032x}" not in cap.traces


def test_finished_traces_are_bounded_and_expire(cap, monkeypatch):
    monkeypatch.setattr(cap, "MAX_FINISHED", 3)
    for i in range(10):
        cap.remember(f"{i:032x}", cap.FLUSHED)
    assert len(cap.finished_traces) == 3
    cap.clock[0] += cap.FINISHED_TTL_SECONDS + 1
    assert cap.why_finished(next(iter(cap.finished_traces))) is None


def test_a_trace_that_raises_is_counted_and_the_rest_continue(cap, monkeypatch, capsys):
    feed(cap, export(root_call()))
    feed(cap, export(root_call(trace=TRACE_B)))
    original = cap.build_sample

    def flaky(trace_id, spans):
        if trace_id == TRACE_A:
            raise RuntimeError("SECRET content")
        return original(trace_id, spans)

    monkeypatch.setattr(cap, "build_sample", flaky)
    cap.clock[0] += 11
    cap.tick()
    err = capsys.readouterr().err
    assert cap.stats["trace_errors"] == 1 and len(cap.printed) == 1
    assert "RuntimeError" in err and "SECRET" not in err


# ---- hostile input ----


def test_invalid_spans_are_dropped_counted_and_do_not_stop_the_batch(cap):
    good = root_call()
    specs = [
        {"trace_id": "00" * 16, "span_id": "0000000000000003"},  # All-zero trace id.
        {"trace_id": TRACE_A, "span_id": "00" * 4},  # Short span id.
        {"trace_id": TRACE_A, "span_id": "0000000000000004", "parent": "ab"},  # Short parent.
        {"trace_id": TRACE_A, "span_id": "0000000000000005", "raw_end": 2**64 - 1},  # The largest time still works.
        {"trace_id": "ab" * 8, "span_id": "0000000000000006"},  # Short trace id.
        good,
    ]
    spans, invalid, marked = decode(cap, export(*specs))
    assert invalid == 4 and len(spans) == 2 and marked == set()


def test_a_bad_span_with_the_marker_still_marks_its_valid_trace(cap):
    bad = {"trace_id": TRACE_A, "span_id": "00" * 3, "trace_state": "mb=1"}
    spans, invalid, marked = decode(cap, export(bad, root_call()))
    assert invalid == 1 and marked == {TRACE_A}
    cap.ingest(spans, marked)
    cap.clock[0] += 50
    cap.tick()
    assert cap.printed == [] and cap.stats["benchmark_traces_dropped"] == 1


def test_garbage_and_bad_encoding_raise_value_error(cap):
    for body, enc in ((b"\xff\xff\xffnot protobuf", None), (b"junk", "gzip"), (b"", "br"), (b"x", "deflate")):
        with pytest.raises(ValueError):
            decode(cap, body, enc)


def test_gzip_bomb_is_refused_without_inflating(cap, monkeypatch):
    monkeypatch.setattr(cap, "MAX_BODY_BYTES", 100_000)
    bomb = gzip.compress(b"\0" * 50_000_000)
    assert len(bomb) < 100_000
    with pytest.raises(ValueError):
        decode(cap, bomb, "gzip")


def test_gzip_body_round_trips(cap):
    spans, invalid, _ = decode(cap, gz(export(root_call())), "gzip")
    assert len(spans) == 1 and invalid == 0


def test_the_stats_line_has_every_counter(cap):
    line = cap.stats_line()
    for name in cap.STAT_NAMES:
        assert f"{name}=" in line
    assert line.startswith("capture-otlp: spans_received=0 traces_flushed=0")


# ---- the HTTP receiver ----


@pytest.fixture
def receiver(cap):
    servers = []

    def make(secret=None, host="127.0.0.1"):
        server = cap.make_server(host, 0, secret)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server.server_address[1]

    yield make
    for s in servers:
        s.shutdown()
        s.server_close()


def post(port, body=b"", headers=None, path="/v1/traces", method="POST", host=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"Content-Type": "application/x-protobuf", "Content-Length": str(len(body)), **(headers or {})}
    conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    conn.putheader("Host", host or f"127.0.0.1:{port}")
    for k, v in h.items():
        conn.putheader(k, v)
    conn.endheaders(body)
    resp = conn.getresponse()
    data = resp.read()
    result = (resp.status, {k.lower(): v for k, v in resp.getheaders()}, data)
    conn.close()
    return result


def test_good_post_is_accepted_and_buffered(cap, receiver):
    port = receiver()
    status, headers, _ = post(port, export(root_call()))
    assert status == 200 and len(cap.traces) == 1
    status, *_ = post(port, gz(export(root_call(trace=TRACE_B))), {"Content-Encoding": "gzip"})
    assert status == 200 and len(cap.traces) == 2


def test_success_is_an_empty_protobuf_response(cap, receiver):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse

    status, headers, data = post(receiver(), export(root_call()))
    assert (status, headers["content-type"]) == (200, "application/x-protobuf")
    assert data == ExportTraceServiceResponse().SerializeToString() == b""


def test_only_post_v1_traces(cap, receiver):
    port = receiver()
    assert post(port, b"", path="/other")[0] == 404
    assert post(port, b"", path="/v1/metrics")[0] == 404


def test_options_gives_405_and_no_cors_headers(cap, receiver):
    status, headers, _ = post(receiver(), method="OPTIONS", headers={"Origin": "http://evil.test"})
    assert status == 405 and not any(k.startswith("access-control") for k in headers)


def test_origin_header_is_refused(cap, receiver):
    assert post(receiver(), export(root_call()), {"Origin": "http://evil.test"})[0] == 403
    assert cap.traces == {}


def test_host_header_is_checked_on_a_loopback_bind(cap, receiver):
    port = receiver()
    assert post(port, export(root_call()), host="evil.test")[0] == 403
    assert post(port, export(root_call()), host=f"evil.test:{port}")[0] == 403
    assert post(port, export(root_call()), host=f"localhost:{port}")[0] == 200
    assert post(port, export(root_call(trace=TRACE_B)), host=f"[::1]:{port}")[0] == 200


def test_secret_is_required_and_compared(cap, receiver):
    port = receiver(secret="s3cret")
    assert post(port, export(root_call()))[0] == 401
    assert post(port, export(root_call()), {"Authorization": "Bearer wrong"})[0] == 401
    assert post(port, export(root_call()), {"Authorization": "Bearer s3cret"})[0] == 200


def test_media_type_and_size_and_garbage(cap, receiver, monkeypatch):
    port = receiver()
    assert post(port, b"{}", {"Content-Type": "application/json"})[0] == 415
    assert post(port, b"{}", {"Content-Type": "text/plain"})[0] == 415
    assert post(port, b"\xff\xfe junk")[0] == 400
    monkeypatch.setattr(cap, "MAX_BODY_BYTES", 10)
    assert post(port, b"x" * 100)[0] == 413
    assert cap.stats["bad_requests"] >= 4


def raw(port, data, read=True):
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    s.sendall(data)
    out = b""
    if read:
        try:
            while chunk := s.recv(4096):
                out += chunk
        except (TimeoutError, ConnectionError):
            pass
    s.close()
    return out


def test_bad_content_length_is_400(cap, receiver):
    port = receiver()
    request = b"POST /v1/traces HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/x-protobuf\r\n"
    out = raw(port, request % port + b"Content-Length: nope\r\n\r\n")
    assert out.startswith(b"HTTP/1.0 400")


def test_the_response_is_http_1_0_and_the_connection_closes(cap, receiver):
    port = receiver()
    out = raw(port, b"POST /nope HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n")
    assert out.startswith(b"HTTP/1.0 404")


def test_a_slow_header_is_closed_at_the_fixed_deadline(cap, receiver, monkeypatch):
    monkeypatch.setattr(cap, "HEADER_SECONDS", 1.0)
    port = receiver()
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    started = time.monotonic()
    s.sendall(b"POST /v1/traces HTTP/1.1\r\n")
    closed = False
    while time.monotonic() - started < 8:
        time.sleep(0.2)
        try:
            s.sendall(b"X-Drip: 1\r\n")  # A byte now and then does not extend the deadline.
        except OSError:
            closed = True
            break
    s.close()
    assert closed and time.monotonic() - started < 6
    assert cap.stats["deadline_closed"] >= 1


def test_a_slow_body_is_closed_at_the_total_deadline(cap, receiver, monkeypatch):
    monkeypatch.setattr(cap, "TOTAL_SECONDS", 1.5)
    port = receiver()
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    head = b"POST /v1/traces HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/x-protobuf\r\n"
    s.sendall(head % port + b"Content-Length: 1000\r\n\r\n")
    started = time.monotonic()
    closed = False
    while time.monotonic() - started < 8:
        time.sleep(0.2)
        try:
            s.sendall(b"x")
        except OSError:
            closed = True
            break
    s.close()
    assert closed and time.monotonic() - started < 6


def test_extra_connections_over_the_cap_get_503(cap, monkeypatch):
    monkeypatch.setattr(cap, "MAX_HANDLERS", 2)
    monkeypatch.setattr(cap, "BUSY_WAIT_SECONDS", 0.2)
    server = cap.make_server("127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    idle = [socket.create_connection(("127.0.0.1", port)) for _ in range(2)]  # Hold both slots.
    time.sleep(0.3)
    out = raw(port, b"POST /v1/traces HTTP/1.1\r\nHost: x\r\n\r\n")
    for s in idle:
        s.close()
    server.shutdown()
    server.server_close()
    assert out.startswith(b"HTTP/1.1 503") and b"Retry-After: 1" in out
    assert cap.stats["busy_refused"] >= 1


# ---- the whole script ----


def start_script(*flags, env=None):
    return popen_argv(
        [sys.executable, str(script_path("capture-otlp")), *flags],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_listening(port):
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return
        except OSError:
            time.sleep(0.1)
    raise AssertionError("script did not listen")


def test_the_pipe_end_to_end_and_clean_exit_on_sigterm():
    port = free_port()
    p = start_script("--port", str(port), "--quiet-seconds", "1")
    wait_listening(port)
    assert post(port, export(root_call()))[0] == 200
    assert post(port, export(root_call(trace=TRACE_B, trace_state="mb=1")))[0] == 200
    time.sleep(3)
    p.send_signal(signal.SIGTERM)
    out, err = p.communicate(timeout=15)
    assert p.returncode == 0
    lines = [json.loads(x) for x in out.splitlines()]
    for sample in lines:
        check_captured(sample)
    assert [x["id"] for x in lines] == [TRACE_A]
    assert "benchmark_traces_dropped=1" in err and "traces_flushed=1" in err
    assert "no shared secret" in err
    assert "QQuserQQ" not in err and "QQreplyQQ" not in err  # No message content in the log.


def test_a_closed_stdout_ends_the_script_without_a_crash():
    port = free_port()
    p = start_script("--port", str(port), "--quiet-seconds", "0")
    assert p.stdout is not None
    p.stdout.close()
    wait_listening(port)
    post(port, export(root_call()))
    time.sleep(2.5)
    p.send_signal(signal.SIGINT)
    _, err = p.communicate(timeout=15)
    assert p.returncode == 0 and "Traceback" not in err


def test_secret_env_and_non_loopback_warning():
    port = free_port()
    env = {**os.environ, "TEST_OTLP_SECRET": "s3cret"}
    p = start_script("--port", str(port), "--secret-env", "TEST_OTLP_SECRET", env=env)
    wait_listening(port)
    assert post(port, export(root_call()))[0] == 401
    p.send_signal(signal.SIGINT)
    _, err = p.communicate(timeout=15)
    assert "s3cret" not in err and "no shared secret" not in err
    p = start_script("--port", str(free_port()), "--host", "0.0.0.0")
    time.sleep(1.5)
    p.send_signal(signal.SIGINT)
    _, err = p.communicate(timeout=15)
    assert "not a local address" in err


def test_unset_secret_env_and_busy_port_exit_2():
    p = start_script("--secret-env", "TEST_OTLP_UNSET_SECRET_XYZ")
    p.communicate(timeout=15)
    assert p.returncode == 2
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))
    holder.listen()
    p = start_script("--port", str(holder.getsockname()[1]))
    p.communicate(timeout=15)
    holder.close()
    assert p.returncode == 2


# ---- chunked bodies ----


def post_chunked(port, *pieces, headers=None):
    """`http.client` sends a body from an iterable with `Transfer-Encoding: chunked` and no Content-Length."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"Content-Type": "application/x-protobuf", **(headers or {})}
    conn.request("POST", "/v1/traces", body=iter(pieces), headers=h, encode_chunked=True)
    status = conn.getresponse().status
    conn.close()
    return status


def raw_post(port, headers: bytes, body: bytes = b""):
    """The status of a request written byte by byte, after which the client closes its side."""
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    head = b"POST /v1/traces HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/x-protobuf\r\n" % port
    s.sendall(head + headers + b"\r\n" + body)
    s.shutdown(socket.SHUT_WR)
    out = b""
    try:
        while chunk := s.recv(4096):
            out += chunk
    except (TimeoutError, ConnectionError):
        pass
    s.close()
    return int(out.split()[1])


def test_a_chunked_body_is_ingested(cap, receiver):
    body = export(root_call())
    assert post_chunked(receiver(), body[:7], body[7:]) == 200
    assert cap.stats["spans_received"] == 1 and len(cap.traces) == 1


def test_a_gzip_chunked_body_is_ingested(cap, receiver):
    body = gz(export(root_call()))
    assert post_chunked(receiver(), body[:5], body[5:], headers={"Content-Encoding": "gzip"}) == 200
    assert cap.stats["spans_received"] == 1


def test_chunk_extensions_and_trailers_are_accepted(cap, receiver):
    body = export(root_call())
    chunked = b"%X;name=value\r\n%s\r\n0\r\nX-Trailer: 1\r\n\r\n" % (len(body), body)
    assert raw_post(receiver(), b"Transfer-Encoding: chunked\r\n", chunked) == 200
    assert cap.stats["spans_received"] == 1


def test_a_chunked_body_over_the_cap_is_413_like_a_fixed_one(cap, receiver, monkeypatch):
    monkeypatch.setattr(cap, "MAX_BODY_BYTES", 10)
    port = receiver()
    assert post(port, b"x" * 11)[0] == 413
    assert post_chunked(port, b"x" * 6, b"x" * 5) == 413  # Each chunk is under the cap: the total is not.
    assert cap.stats["bad_requests"] == 2


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"zz\r\n",
        b"-1\r\n",
        b"0x1\r\na\r\n0\r\n\r\n",
        b"3\r\nabc",
        b"3\r\nabcXX0\r\n\r\n",
        b"5\r\nab",
        b"3\nabc\n0\n\n",
        b"0\r\n",
        b"1" * 2000 + b"\r\n",
    ],
)
def test_a_malformed_chunked_body_is_400(cap, receiver, body):
    assert raw_post(receiver(), b"Transfer-Encoding: chunked\r\n", body) == 400
    assert cap.stats["bad_requests"] == 1 and cap.traces == {}


def test_a_body_without_a_length_or_chunks_is_411(cap, receiver):
    assert raw_post(receiver(), b"") == 411
    assert cap.stats["bad_requests"] == 1


def test_another_transfer_coding_is_501(cap, receiver):
    assert raw_post(receiver(), b"Transfer-Encoding: gzip, chunked\r\n") == 501


def test_a_body_shorter_than_its_length_is_400(cap, receiver):
    body = export(root_call())
    assert raw_post(receiver(), b"Content-Length: %d\r\n" % (len(body) + 10), body) == 400
    assert cap.traces == {}


@pytest.mark.parametrize("key", ["x-morganaboard-benchmark-example-id", "x_morganaboard_benchmark_example_id"])
def test_both_spellings_of_the_header_attribute_mark_a_trace(cap, key):
    feed(
        cap,
        export(
            root_call(),
            {"trace_id": TRACE_A, "span_id": "0000000000000002", "attributes": {f"http.request.header.{key}": "c1"}},
        ),
    )
    assert cap.stats["benchmark_traces_dropped"] == 1 and cap.traces == {}


def test_a_marker_on_the_resource_drops_the_trace(cap):
    request = ExportTraceServiceRequest()
    add_span(request, **root_call())
    attribute = request.resource_spans[0].resource.attributes.add()
    attribute.key, attribute.value.string_value = "mb.benchmark_example_id", "c1"
    feed(cap, request.SerializeToString())
    assert cap.stats["benchmark_traces_dropped"] == 1 and cap.traces == {}


def ipv6_loopback_works():
    """`socket.has_ipv6` only says how Python was built. A CI container can have no `::1`."""
    try:
        with socket.socket(socket.AF_INET6) as probe:
            probe.bind(("::1", 0))
    except OSError:
        return False
    return True


@pytest.mark.skipif(not ipv6_loopback_works(), reason="no IPv6 loopback on this machine")
def test_listens_on_the_ipv6_loopback(cap, receiver):
    port = receiver(host="::1")
    body = export(root_call())
    conn = http.client.HTTPConnection("::1", port, timeout=10)
    conn.request("POST", "/v1/traces", body, {"Content-Type": "application/x-protobuf"})
    assert conn.getresponse().status == 200 and len(cap.traces) == 1
    conn.close()
