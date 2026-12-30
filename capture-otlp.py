#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["opentelemetry-proto>=1.20"]
# ///
# Install: pip install "opentelemetry-proto>=1.20"
r"""capture-otlp.py - turn the OpenTelemetry traces of your live agent into MorganaBoard samples.

Run the whole pipe, then point the OTLP exporter of your agent at http://127.0.0.1:4318/v1/traces:

  python capture-otlp.py --port 4318 | mb monitor capture --monitor <id>

The script listens for OTLP traces over HTTP (protobuf). It groups the spans of each trace. When a
trace is complete, it finds the user message and the agent message in the model call spans, and writes
one sample per line. Benchmark traffic (see "How benchmark traffic is kept out" in the README) is dropped.

  --port N             Port to listen on (default 4318).
  --host ADDRESS       Address to listen on (default 127.0.0.1: this machine only).
  --quiet-seconds S    A trace is done when its root span has ended and no span came for S seconds
                       (default 30). A trace older than 120 seconds is done anyway.
  --secret-env NAME    Optional. Environment variable with a shared secret. Requests must send
                       "Authorization: Bearer <secret>". Set one on a shared machine or a non-local address.

What your agent must do: send spans that hold the model call WITH the message text, over OTLP/HTTP protobuf
(OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf). If your spans look different, change read_llm_call() below.
If a trace has model calls but no message text, the script says so.

One sample for each trace. The user message is from the model call that STARTED first; the agent message is from
the model call that ENDED last. If your agent calls a model first for something else (a query rewrite, a guardrail,
a router), or last (a judge, a title), the sample holds that internal text: edit build_sample() to pick your calls,
or make read_llm_call() return None for the calls that do not belong to the conversation.

Tested with (mocked model, no real calls; the names on the right are the recordings of these tests):
  opentelemetry-instrumentation-openai-v2 2.4b0, content in spans   recorded_otel_openai_v2
  opentelemetry-instrumentation-openai 0.64.1 (OpenLLMetry)         recorded_openllmetry_openai
  opentelemetry-instrumentation-openai 0.40.14 (old OpenLLMetry)    recorded_openllmetry_openai_old
  logfire 6.2.0, instrument_openai                                  recorded_logfire_openai
  openinference-instrumentation-openai 0.1.80                       recorded_openinference_openai
  openinference-instrumentation-langchain 0.1.93                    recorded_langchain_openinference
  openinference-instrumentation-llama-index 4.7.14                  recorded_llamaindex_openinference
  pydantic-ai-slim 2.81.0 with logfire 6.2.0 (a tool call)          recorded_pydantic_ai_logfire
  OpenTelemetry SDK 1.46.1 with instrumentation-fastapi 0.67b1: only the transport and the benchmark marker are tested;
    the model call span was built by hand                           recorded_otel_fastapi
  No message text (no sample, one warning): recorded_otel_openai_v2_default, recorded_openinference_openai_hidden
Should work, not tested: other OpenInference or OpenLLMetry instrumentors (Anthropic, Bedrock, ...).
Does not work: reading from Langfuse, LangSmith, Datadog, Arize or the Logfire cloud; gRPC; OTLP JSON.
Exit codes: 0 ok (also after Ctrl+C), 2 bad flags or the port is in use.
"""

import argparse
import hmac
import io
import json
import os
import re
import signal
import socket
import sys
import threading
import time
import zlib
from collections import OrderedDict, namedtuple
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Limits. They are fixed on purpose: a customer does not need to tune them.
MAX_BODY_BYTES = 16 * 1024 * 1024  # Also the limit after gzip.
MAX_CHUNK_LINE = 1000  # A chunk size line or a trailer line of a chunked body.
MAX_HANDLERS = 32  # Requests at the same time. One more waits BUSY_WAIT_SECONDS, then gets 503.
BUSY_WAIT_SECONDS = 1.0
HEADER_SECONDS = 10.0  # From accept to the end of the headers. Fixed: a byte that arrives does not extend it.
TOTAL_SECONDS = 30.0  # From accept to the end of the body. Also fixed.
MAX_TRACE_SECONDS = 120.0  # A trace is flushed at this age even if it is not quiet.
MAX_TRACES = 1000
MAX_SPANS = 50_000
FINISHED_TTL_SECONDS = 3600.0  # How long a finished trace id is remembered.
MAX_FINISHED = 200_000
STATS_SECONDS = 60.0

TRACE_ID = re.compile(r"[0-9a-f]{32}")
SPAN_ID = re.compile(r"[0-9a-f]{16}")
CHUNK_SIZE = re.compile(rb"[0-9A-Fa-f]{1,16}")  # int() alone would also take "-1", "0x1" and "1_0".
BENCHMARK_ATTRIBUTES = (
    "http.request.header.x-morganaboard-benchmark-example-id",  # The current HTTP semantic convention.
    "http.request.header.x_morganaboard_benchmark_example_id",  # Older instrumentations.
    "mb.benchmark_example_id",  # Also a resource attribute: feed-stdin.py sets it for its command.
)
LOOPBACK = ("127.0.0.1", "localhost", "[::1]")
STAT_NAMES = [
    "spans_received",
    "traces_flushed",
    "benchmark_traces_dropped",
    "benchmark_leaked",
    "incomplete_dropped",
    "noise_traces",
    "unmapped_traces",
    "no_content_traces",
    "overflow_dropped",
    "bad_requests",
    "invalid_spans",
    "trace_errors",
    "busy_refused",
    "deadline_closed",
]
NO_CONTENT_HELP = (
    "a trace has model calls but no message text, so no sample was made. Turn on content capture in your "
    "instrumentation: OpenTelemetry openai-v2 needs OTEL_SEMCONV_STABILITY_OPT_IN=gen_ai_latest_experimental and "
    "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=SPAN_ONLY (log record content is not read); OpenLLMetry "
    "needs TRACELOOP_TRACE_CONTENT=true; OpenInference needs OPENINFERENCE_HIDE_INPUTS and _HIDE_OUTPUTS unset."
)
# Why a trace is finished. BENCHMARK: it has the marker. PRINTED: its sample is out. FLUSHED: closed with no
# sample (nothing to make one from, or dropped to stay under a limit).
BENCHMARK, FLUSHED, PRINTED = "benchmark", "flushed", "printed"

Span = namedtuple("Span", "trace_id span_id parent start_ns end_ns trace_state attrs")

lock = threading.Lock()
stop = threading.Event()
now = time.monotonic  # Tests replace this.
stats = dict.fromkeys(STAT_NAMES, 0)
traces = {}  # trace id -> {"spans", "first", "last", "root_ended"}. In order of the first span.
# Finished traces: trace id -> (expires, why), in order of expiry. A late span of one of them is ignored,
# so it cannot start a second sample, or a sample of a benchmark trace.
finished_traces = OrderedDict()


def warn(text):
    print(f"capture-otlp: {text}", file=sys.stderr, flush=True)


def stats_line():
    return "capture-otlp: " + " ".join(f"{name}={stats[name]}" for name in STAT_NAMES)


def bump(name):
    with lock:
        stats[name] += 1


# ---- Change this function if your agent's spans look different ----------------------------------


def read_llm_call(span):
    """Return None when the span is not a model call. Else return (input messages, output messages).

    A message is (role, text). The text is plain text; leave tool calls and images out.
    A model call without any message text returns ([], []): the instrumentation did not record content.
    """
    a = span.attrs
    if "gen_ai.input.messages" in a or "gen_ai.output.messages" in a:
        # OpenTelemetry GenAI (openai-v2 with SPAN_ONLY content), OpenLLMetry, Logfire, Pydantic AI.
        return genai_messages(a.get("gen_ai.input.messages")), genai_messages(a.get("gen_ai.output.messages"))
    if "gen_ai.prompt.0.role" in a or "gen_ai.completion.0.role" in a:
        # Older OpenLLMetry (Traceloop): flat gen_ai.prompt.N.role and .content.
        return flat_messages(a, "gen_ai.prompt", ""), flat_messages(a, "gen_ai.completion", "")
    if a.get("openinference.span.kind") == "LLM":
        # OpenInference (OpenAI, LangChain, LlamaIndex): llm.input_messages.N.message.content.
        ins = flat_messages(a, "llm.input_messages", ".message")
        outs = flat_messages(a, "llm.output_messages", ".message")
        if not ins and not outs:  # No messages: use plain input.value and output.value text (not JSON).
            if text_of(a.get("input.value")) and not is_json_or_hidden(a, "input"):
                ins = [("user", a["input.value"])]
            if text_of(a.get("output.value")) and not is_json_or_hidden(a, "output"):
                outs = [("assistant", a["output.value"])]
        return ins, outs
    if a.get("gen_ai.operation.name") in ("chat", "text_completion", "generate_content"):
        return [], []  # A model call with no content. The official OpenTelemetry instrumentation does this by default.
    return None


def is_json_or_hidden(a, kind):
    value = text_of(a.get(f"{kind}.value"))
    return a.get(f"{kind}.mime_type") == "application/json" or value.lstrip()[:1] in "{[" or value == "__REDACTED__"


def text_of(value):
    return value if isinstance(value, str) else ""


def genai_messages(value):
    """A JSON list of {"role": ..., "parts": [{"type": "text", "content": ...}]}."""
    try:
        items = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return []
    messages = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        parts = item.get("parts")
        if isinstance(parts, list):
            text = "".join(
                text_of(p.get("content")) for p in parts if isinstance(p, dict) and p.get("type", "text") == "text"
            )
        else:
            text = text_of(item.get("content"))
        messages.append((text_of(item.get("role")), text))
    return messages


def flat_messages(a, prefix, middle):
    """Flat attributes: PREFIX.N<middle>.role and .content (or .contents.M.message_content.text)."""
    messages, i = [], 0
    while f"{prefix}.{i}{middle}.role" in a:
        base = f"{prefix}.{i}{middle}"
        text = text_of(a.get(f"{base}.content"))
        j = 0
        while not text and f"{base}.contents.{j}.message_content.type" in a:
            text += text_of(a.get(f"{base}.contents.{j}.message_content.text"))
            j += 1
        messages.append((text_of(a[f"{base}.role"]), text))
        i += 1
    return messages


# ---- Find benchmark traffic ---------------------------------------------------------------------


def is_benchmark(trace_state, attrs):
    """Any `mb` key in tracestate (a list of key=value), or one of BENCHMARK_ATTRIBUTES."""
    keys = [entry.strip().partition("=")[0].strip() for entry in trace_state.split(",") if "=" in entry]
    return "mb" in keys or any(attrs.get(name) not in (None, "", []) for name in BENCHMARK_ATTRIBUTES)


# ---- Decode a request ---------------------------------------------------------------------------


def pb_value(value):
    kind = value.WhichOneof("value")
    if kind is None:
        return None
    inner = getattr(value, kind)
    if kind == "array_value":
        return [pb_value(v) for v in inner.values]
    if kind == "kvlist_value":
        return {v.key: pb_value(v.value) for v in inner.values}
    return inner.hex() if kind == "bytes_value" else inner


def gunzip(body):
    decoder = zlib.decompressobj(wbits=31)
    data = decoder.decompress(body, MAX_BODY_BYTES)  # max_length: a gzip bomb stops here.
    if decoder.unconsumed_tail:
        raise ValueError("body too large after gunzip")
    return data


def decode(body, encoding):
    """Return (spans, invalid span count, trace ids that carry the marker). Raise ValueError for a bad body."""
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    encoding = (encoding or "identity").strip().lower()
    if encoding not in ("identity", "gzip"):
        raise ValueError("unsupported Content-Encoding")
    try:
        request = ExportTraceServiceRequest()
        request.ParseFromString(gunzip(body) if encoding == "gzip" else body)
    except Exception:  # zlib.error, protobuf DecodeError: nothing in the text is kept.
        raise ValueError("bad body") from None
    spans, invalid, marked = [], 0, set()
    for resource in request.resource_spans:
        # A marker on the resource marks every trace of its spans.
        of_benchmark = is_benchmark("", {a.key: pb_value(a.value) for a in resource.resource.attributes})
        for scope in resource.scope_spans:
            for raw in scope.spans:
                try:
                    ids = raw.trace_id.hex(), raw.span_id.hex(), raw.parent_span_id.hex()
                    start, end = raw.start_time_unix_nano, raw.end_time_unix_nano
                    attrs = {a.key: pb_value(a.value) for a in raw.attributes}
                    good_trace = TRACE_ID.fullmatch(ids[0]) and set(ids[0]) != {"0"}
                    good = SPAN_ID.fullmatch(ids[1]) and (not ids[2] or SPAN_ID.fullmatch(ids[2]))
                    if good_trace and of_benchmark:
                        marked.add(ids[0])
                    if good_trace and good:
                        spans.append(Span(ids[0], ids[1], ids[2], start, end, raw.trace_state, attrs))
                        continue
                    invalid += 1  # A bad span is dropped. But a bad span with the marker still marks its trace.
                    if good_trace and is_benchmark(raw.trace_state, attrs):
                        marked.add(ids[0])
                except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
                    invalid += 1
    return spans, invalid, marked


# ---- Buffer and decide --------------------------------------------------------------------------


def why_finished(trace_id):
    """BENCHMARK, FLUSHED or PRINTED for a finished trace. None for any other."""
    known = finished_traces.get(trace_id)
    if known and known[0] <= now():
        del finished_traces[trace_id]
        known = None
    return known[1] if known else None


def remember(trace_id, why):
    finished_traces.pop(trace_id, None)
    finished_traces[trace_id] = (now() + FINISHED_TTL_SECONDS, why)
    while finished_traces:  # In order of expiry: drop the expired entries, then the oldest if there are too many.
        oldest, (expires, _) = next(iter(finished_traces.items()))
        if expires > now() and len(finished_traces) <= MAX_FINISHED:
            break
        del finished_traces[oldest]


def ingest(spans, marked_ids=()):
    """Take the spans of one request. A benchmark trace is dropped. A late span never starts a sample."""
    by_trace = {trace_id: [] for trace_id in marked_ids}
    for span in spans:
        by_trace.setdefault(span.trace_id, []).append(span)
    with lock:
        stats["spans_received"] += len(spans)
        for trace_id, group in by_trace.items():
            known = why_finished(trace_id)
            marked = trace_id in marked_ids or any(is_benchmark(s.trace_state, s.attrs) for s in group)
            if known == PRINTED and marked:
                stats["benchmark_leaked"] += 1
                remember(trace_id, BENCHMARK)  # Report each trace once.
                warn(
                    f"LEAK: trace {trace_id} carries the benchmark marker but its sample was already printed. "
                    "Delete that sample. Raise --quiet-seconds. Do not rely on this script alone"
                )
            if known is not None:
                continue
            if marked:
                drop(trace_id)
                remember(trace_id, BENCHMARK)
                stats["benchmark_traces_dropped"] += 1
                continue
            entry = traces.setdefault(trace_id, {"spans": [], "first": now(), "root_ended": False})
            entry["spans"] += group
            entry["last"] = now()
            entry["root_ended"] = entry["root_ended"] or any(not s.parent and s.end_ns > 0 for s in group)
            while len(traces) > MAX_TRACES or sum(len(e["spans"]) for e in traces.values()) > MAX_SPANS:
                oldest = next(iter(traces))
                drop(oldest)
                remember(oldest, FLUSHED)
                stats["overflow_dropped"] += 1


def drop(trace_id):
    return traces.pop(trace_id, None)


def take(trace_ids):
    taken = []
    for trace_id in trace_ids:
        taken.append((trace_id, traces.pop(trace_id)["spans"]))
        remember(trace_id, FLUSHED)
    return taken


def tick():
    """Print the traces that are done."""
    with lock:
        t = now()
        done = [
            i
            for i, e in traces.items()
            if (e["root_ended"] and t - e["last"] >= args.quiet_seconds) or t - e["first"] >= MAX_TRACE_SECONDS
        ]
        process(take(done))


def close():
    """At shutdown print the traces whose root span ended. Count the others as incomplete."""
    with lock:
        process(take([i for i, e in traces.items() if e["root_ended"]]))
        stats["incomplete_dropped"] += len(traces)
        traces.clear()


# ---- Make samples -------------------------------------------------------------------------------


def process(batch):
    for trace_id, spans in batch:
        try:
            sample = build_sample(trace_id, spans)
            if sample in ("noise", "unmapped", "no_content"):
                stats[f"{sample}_traces"] += 1  # type: ignore[operator]
                if sample == "no_content" and stats["no_content_traces"] == 1:
                    warn(NO_CONTENT_HELP)
                continue
            emit(sample)
            stats["traces_flushed"] += 1
            remember(trace_id, PRINTED)
        except Exception as exc:  # One bad trace must not stop the script. Class name only: no content.
            stats["trace_errors"] += 1
            warn(f"dropped trace {trace_id}: {type(exc).__name__} while processing it")


def build_sample(trace_id, spans):
    """The sample line (a dict), or "noise" (no model call), "no_content" or "unmapped".

    "no_content": model calls, but no message text in any of them. "unmapped": a model call, no user message.

    The user message is the last user message of the EARLIEST model call. The agent message is the last
    assistant text of the LATEST-ENDING model call ("" if there is none).

    EDIT THIS IF your agent makes other model calls before the answer (rewrite, guardrail, router) or after it
    (judge, title): choose your own first and last call below.
    """
    calls = [(s, c) for s in sorted(spans, key=lambda s: s.start_ns) if (c := read_llm_call(s))]
    if not calls:
        return "noise"
    if not any(ins or outs for _, (ins, outs) in calls):
        return "no_content"
    first_in = min(calls, key=lambda sc: sc[0].start_ns)[1][0]
    last_out = max(calls, key=lambda sc: sc[0].end_ns)[1][1]
    visible = [m for m in first_in if m[0] != "system"]
    users = [i for i, m in enumerate(visible) if m[0] == "user" and m[1]]
    if not users:
        return "unmapped"
    replies = [text for role, text in last_out if role == "assistant" and text]
    start_ns = min((s.start_ns for s in spans if s.start_ns), default=0)
    user_time = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=start_ns // 1000)
    return {
        "id": trace_id,
        "inputs": {"messages": [{"role": r, "content": t} for r, t in visible[: users[-1] + 1]]},
        "outputs": {
            "response": replies[-1] if replies else "",
            "environment": {"user_time": user_time.isoformat().replace("+00:00", "Z")},
        },
    }


def emit(sample):
    try:
        # ASCII: no pipe encoding can break it. JSON decodes \uXXXX.
        print(json.dumps(sample, ensure_ascii=True, separators=(",", ":")), flush=True)
    except BrokenPipeError:  # The next program in the pipe has gone.
        stop.set()
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


# ---- The HTTP receiver --------------------------------------------------------------------------


class BodyTooLargeError(Exception):
    pass


def read_line(stream):
    """One CRLF line of a chunked body, without the CRLF. Raise ValueError for a longer or a cut line."""
    line = stream.readline(MAX_CHUNK_LINE)
    if not line.endswith(b"\r\n"):
        raise ValueError("bad chunk line")
    return line[:-2]


def read_chunked(stream):
    """Read a chunked body (RFC 9112 section 7.1). Raise ValueError for a bad body, BodyTooLargeError over the limit."""
    body = bytearray()
    while True:
        size_text = read_line(stream).split(b";")[0].strip()  # What follows ";" is a chunk extension.
        if not CHUNK_SIZE.fullmatch(size_text):
            raise ValueError("bad chunk size")
        size = int(size_text, 16)
        if size == 0:
            break
        if len(body) + size > MAX_BODY_BYTES:  # Before the read: a huge size allocates nothing.
            raise BodyTooLargeError
        data = stream.read(size + 2)
        if len(data) != size + 2 or not data.endswith(b"\r\n"):
            raise ValueError("bad chunk")
        body += data[:-2]
    while read_line(stream):  # Trailer fields, then an empty line. The deadline of the request ends a flood.
        pass
    return bytes(body)


class Server(ThreadingHTTPServer):
    """A threading server with a cap on handler threads. A connection over the cap gets 503."""

    daemon_threads = True

    def __init__(self, address, handler):
        if ":" in address[0]:  # An IPv6 address, for example ::1.
            self.address_family = socket.AF_INET6
        super().__init__(address, handler)
        self.slots = threading.BoundedSemaphore(MAX_HANDLERS)

    def process_request(self, request, client_address):
        if not self.slots.acquire(timeout=BUSY_WAIT_SECONDS):
            bump("busy_refused")
            try:
                request.settimeout(1)  # type: ignore[union-attr]
                request.sendall(  # type: ignore[union-attr]
                    b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 1\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:  # The thread did not start: give the slot back.
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class DeadlineReader(io.RawIOBase):
    """Read from a connection with a fixed deadline. The time left shrinks with the clock, not with bytes."""

    def __init__(self, handler):
        self.handler = handler

    def readable(self):
        return True

    def readinto(self, buffer):
        left = self.handler.deadline - time.monotonic()
        try:
            if left <= 0:
                raise TimeoutError("request deadline")
            self.handler.connection.settimeout(left)
            return self.handler.connection.recv_into(buffer)
        except TimeoutError:
            if not self.handler.expired:  # Count once.
                self.handler.expired = True
                bump("deadline_closed")
            raise


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # One request for each connection: no idle connection holds a slot.
    secret = None
    bind_host = "127.0.0.1"

    def setup(self):
        super().setup()
        self.started = time.monotonic()
        self.deadline = self.started + HEADER_SECONDS
        self.expired = False
        self.rfile = io.BufferedReader(DeadlineReader(self))

    def handle(self):
        try:
            super().handle()
        except OSError:  # Includes the deadline.
            self.close_connection = True

    def refuse(self, status):
        bump("bad_requests")
        self.close_connection = True  # The body, if any, stays unread.
        self.reply(status)

    def do_OPTIONS(self):
        self.refuse(405)  # No CORS reply and no CORS headers: a web page cannot use this receiver.

    def check_headers(self):
        """The status for a request that fails a cheap check, or None. No body is read for these checks."""
        if self.headers.get("Origin") is not None:  # An OTLP exporter sends none. A browser always does.
            return 403
        if self.bind_host in ("127.0.0.1", "::1", "localhost"):  # Stops DNS rebinding.
            port = self.connection.getsockname()[1]
            allowed = {f"{name}:{port}" for name in LOOPBACK}
            if (self.headers.get("Host") or "").lower() not in allowed:
                return 403
        if self.secret is not None:
            given = (self.headers.get("Authorization") or "").encode()
            if not hmac.compare_digest(given, f"Bearer {self.secret}".encode()):
                return 401
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/x-protobuf":
            return 415
        return None

    def do_POST(self):
        if self.path.split("?")[0] != "/v1/traces":
            self.reply(404)
            return
        status = self.check_headers()
        if status:
            self.refuse(status)
            return
        self.deadline = self.started + TOTAL_SECONDS  # The body gets the rest of the total time.
        status, body = self.read_body()
        if status:
            self.refuse(status)
            return
        try:
            spans, invalid, marked = decode(body, self.headers.get("Content-Encoding"))
        except ValueError:  # No detail is kept: it could hold content.
            bump("bad_requests")
            self.reply(400)
            return
        try:
            with lock:
                stats["invalid_spans"] += invalid
            ingest(spans, marked)
        except Exception as exc:  # Never kill the handler thread. Class name only.
            bump("bad_requests")
            warn(f"error while taking a request: {type(exc).__name__}")
            self.reply(500)
            return
        # OTLP/HTTP (https://opentelemetry.io/docs/specs/otlp/): full success is 200 with an ExportTraceServiceResponse,
        # in the Content-Type of the request. We take only protobuf, and an empty message of it has zero bytes.
        self.reply(200, "application/x-protobuf")

    def read_body(self):
        """(None, the whole body), or (the status that refuses it, b""). A body is never taken in part."""
        coding = self.headers.get("Transfer-Encoding")
        if coding is not None:  # It wins over Content-Length (RFC 9112 section 6.3).
            if coding.strip().lower() != "chunked":
                return 501, b""
            try:
                return None, read_chunked(self.rfile)
            except BodyTooLargeError:
                return 413, b""
            except ValueError:
                return 400, b""
        if self.headers.get("Content-Length") is None:
            return 411, b""
        try:
            length = int(self.headers["Content-Length"])
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            return (413 if length > 0 else 400), b""
        body = self.rfile.read(length)
        return (None, body) if len(body) == length else (400, b"")

    def reply(self, status, content_type="text/plain"):
        self.connection.settimeout(5)  # The reply is small. A client that does not read it is not waited for.
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format, *args):
        pass  # The default log line holds the client address.


def make_server(host, port, secret=None):
    handler = type("BoundHandler", (Handler,), {"secret": secret, "bind_host": host})
    return Server((host, port), handler)


# ---- Start --------------------------------------------------------------------------------------


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="capture-otlp.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--port", type=int, default=4318)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--quiet-seconds", type=float, default=30.0)
    p.add_argument("--secret-env")
    return p.parse_args(argv)


def main(argv=None):
    global args
    args = parse_args(argv)
    secret = None
    if args.secret_env:
        secret = os.environ.get(args.secret_env)
        if not secret:
            warn(f"the environment variable {args.secret_env} is not set")
            return 2
    local = args.host in ("127.0.0.1", "::1", "localhost")
    if secret is None and local:
        warn("no shared secret is set (--secret-env): any program on this machine can send traces to this port")
    elif secret is None:
        warn(
            f"WARNING: {args.host} is not a local address. Anyone who can reach this port can inject samples. "
            "Use --secret-env, or listen on 127.0.0.1"
        )
    try:
        server = make_server(args.host, args.port, secret)
    except OSError as exc:
        warn(f"cannot listen on {args.host}:{args.port} ({exc.strerror})")
        return 2
    for signum in (signal.SIGINT, signal.SIGTERM):  # Only set a flag: a trace half way through printing is not cut off.
        signal.signal(signum, lambda *_: stop.set())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    shown = f"[{args.host}]" if ":" in args.host else args.host
    warn(f"listening on http://{shown}:{args.port}/v1/traces")
    next_stats = time.monotonic() + STATS_SECONDS
    while not stop.wait(1.0):
        try:
            tick()
        except Exception as exc:  # A bug or a hostile trace must never stop the receiver.
            warn(f"error in the flush loop: {type(exc).__name__}")
        if time.monotonic() >= next_stats:
            warn(stats_line()[len("capture-otlp: ") :])
            next_stats = time.monotonic() + STATS_SECONDS
    server.shutdown()
    server.server_close()
    close()
    warn(stats_line()[len("capture-otlp: ") :])
    return 0


if __name__ == "__main__":
    sys.exit(main())
