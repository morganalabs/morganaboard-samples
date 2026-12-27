#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
# Install: nothing. This script uses only the Python standard library.
r"""feed-http.py - send each benchmark conversation to your agent over HTTP.

Run the whole pipe:

  mb monitor run --monitor <id> --pull \
    | python feed-http.py --url http://localhost:8000/chat --bearer-env AGENT_TOKEN \
    | mb monitor run --monitor <id> --send

Reads one conversation (JSON) per line on stdin. Sends the last user message to --url.
Writes the same line to stdout with the agent message added.

  --url URL            Agent endpoint (required).
  --body JSON          Request body. {{last_user_message}} is the last user message, {{messages}} the
                       whole list, {{benchmark_example_id}} the id. A value that is only one
                       placeholder keeps its JSON type. Inside a longer text, a list is put in as
                       JSON text. Default: {"message": "{{last_user_message}}"}
  --reply-path PATH    Where the agent message is in the reply, e.g. reply or
                       choices.0.message.content. Default: reply
  --header 'Name: v'   Extra request header. Repeat for more.
  --bearer-env NAME    Send the token in this environment variable as "Authorization: Bearer".
  --insecure           Send a token or key over plain http to another machine. Without it the script stops.
                       This covers --bearer-env and each --header that names one. Trusted networks only.
  --timeout SECONDS    Give up when the whole request (connect, send and the full reply) takes longer
                       (default 60).
  --concurrency N      Conversations at the same time, 1 to 16 (default 1).

OpenAI-compatible agent:
  python feed-http.py --url https://host/v1/chat/completions --bearer-env OPENAI_API_KEY \
    --body '{"model": "my-model", "messages": "{{messages}}"}' --reply-path choices.0.message.content

What your agent must do: read the W3C trace context in the request headers (traceparent,
tracestate) and keep it on its traces. The script marks every request as benchmark traffic.
Exit codes: 0 ok, 1 some input lines were skipped, 2 bad flags.
"""

import argparse
import concurrent.futures
import contextlib
import http.client
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone

MAX_REPLY_BYTES = 8 * 1024 * 1024
MAX_ERROR_CHARS = 300
SAFE_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
CREDENTIAL_HEADER = re.compile(r"auth|cookie|key|token|secret|password", re.IGNORECASE)
PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")
STOP = threading.Event()
write_lock = threading.Lock()


def warn(text):
    print(f"feed-http: {text}", file=sys.stderr, flush=True)


def fail_flags(text):
    warn(text)
    sys.exit(2)


def as_text(value):
    """A value inside a longer string: text as it is, anything else (the message list) as JSON."""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def fill(node, values):
    """Copy a JSON template. Replace {{name}} in strings. A string that is one placeholder keeps its type."""
    if isinstance(node, dict):
        return {k: fill(v, values) for k, v in node.items()}
    if isinstance(node, list):
        return [fill(v, values) for v in node]
    if not isinstance(node, str):
        return node
    whole = PLACEHOLDER.fullmatch(node)
    if whole:
        return values[whole.group(1)]
    return PLACEHOLDER.sub(lambda m: as_text(values[m.group(1)]), node)


def pick(data, path):
    """Follow a dot path such as choices.0.message.content. Raise KeyError when a step is missing."""
    for step in path.split("."):
        if isinstance(data, list) and step.isdigit() and int(step) < len(data):
            data = data[int(step)]
        elif isinstance(data, dict) and step in data:
            data = data[step]
        else:
            raise KeyError(step)
    return data


def marker_headers(example_id):
    """Mark the request as benchmark traffic. W3C trace context, flag 01 = sampled."""
    # randbelow(...) + 1 is never 0: W3C does not allow an id of all zeros.
    trace_id, span_id = (f"{secrets.randbelow(16**size - 1) + 1:0{size}x}" for size in (32, 16))
    return {
        "traceparent": f"00-{trace_id}-{span_id}-01",
        "tracestate": f"mb={example_id}",
        "X-MorganaBoard-Benchmark-Example-Id": example_id,
    }


def cut(sock, expired):
    """Break the connection from the timer thread, so that a blocked read or write ends."""
    expired.set()
    with contextlib.suppress(OSError):
        socket.socket.shutdown(sock, socket.SHUT_RDWR)  # Not SSLSocket.shutdown: the reader uses its state.


def read_reply(resp):
    """The reply body. Raise RuntimeError for a status that is not 2xx, or a reply over the limit."""
    if not 200 <= resp.status < 300:
        reason = "".join(c for c in resp.reason or "" if c.isprintable())[:40]
        raise RuntimeError(f"HTTP {resp.status} {reason}".strip())
    length = resp.getheader("Content-Length", "")
    if length.isdigit() and int(length) > MAX_REPLY_BYTES:
        raise RuntimeError("the reply is too large")
    raw = resp.read(MAX_REPLY_BYTES + 1)
    if len(raw) > MAX_REPLY_BYTES:
        raise RuntimeError("the reply is too large")
    return raw


def agent_message(raw, path):
    """The agent message in a reply body. Raise RuntimeError with a short text that never holds the reply."""
    try:
        reply = json.loads(raw)
    except ValueError:
        raise RuntimeError("the reply is not JSON") from None
    try:
        message = pick(reply, path)
    except KeyError:
        raise RuntimeError(f"the reply has no value at {path!r}") from None
    if not isinstance(message, str):
        raise RuntimeError(f"the value at {path!r} is a {type(message).__name__}, not text")
    if not message:
        raise RuntimeError(f"the value at {path!r} is empty")
    return message


def call_agent(args, case_id, body):
    """POST the body. Return the agent message. Raise RuntimeError with a short text that never holds the reply."""
    headers = {"Content-Type": "application/json", "Accept": "application/json"} | args.extra_headers
    marker = marker_headers(case_id)  # It wins: a header with one of its names, in any letter case, is left out.
    headers = {k: v for k, v in headers.items() if k.lower() not in map(str.lower, marker)} | marker
    parts = urllib.parse.urlsplit(args.url)
    make = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = make(parts.hostname, parts.port, timeout=args.timeout)  # https checks the certificate
    # The socket timeout is for one operation: a reply that trickles never hits it. The timer ends the request.
    started, expired, timer, raw = time.monotonic(), threading.Event(), None, b""
    try:
        conn.connect()
        timer = threading.Timer(args.timeout - (time.monotonic() - started), cut, [conn.sock, expired])
        timer.start()
        # http.client never follows a redirect: a 3xx is an error in read_reply().
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        conn.request("POST", target, json.dumps(body), headers)
        raw = read_reply(conn.getresponse())
    except (OSError, http.client.HTTPException):
        if not expired.is_set():
            raise
    finally:
        if timer:
            timer.cancel()
        conn.close()
    if expired.is_set():  # What was read can be cut short.
        raise TimeoutError
    return agent_message(raw, args.reply_path)


def parse_case(raw):
    """Return (case, last_user_message). Raise ValueError with a reason that has no content."""
    try:
        case = json.loads(raw)
    except ValueError:
        raise ValueError("not JSON") from None
    if not isinstance(case, dict):
        raise ValueError("not a JSON object")
    if not isinstance(case.get("id"), str) or not SAFE_ID.fullmatch(case["id"]):
        raise ValueError('no usable "id"')
    try:
        messages = pick(case, "example.inputs.messages")
    except KeyError:
        messages = None
    if not isinstance(messages, list):
        raise ValueError("no example.inputs.messages list")
    last = case.get("last_user_message")
    if not isinstance(last, str) or not last:
        users = [m.get("content") for m in messages if isinstance(m, dict) and m.get("role") == "user"]
        last = users[-1] if users and isinstance(users[-1], str) else None
    if not last:
        raise ValueError("no user message")
    return case, last


def complete(args, case, last):
    """Call the agent. Return the case with the agent message, or marked failed. Never raise."""
    started = time.monotonic()
    example = case["example"]
    values = {"last_user_message": last, "messages": example["inputs"]["messages"], "benchmark_example_id": case["id"]}
    try:
        message = call_agent(args, case["id"], fill(args.body, values))
        example["outputs"] = {
            "response": message,
            "environment": {"user_time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
        }
        case["failed"] = False
    except Exception as exc:  # One bad call must never drop the conversation.
        if isinstance(exc, RuntimeError):
            error = str(exc)
        elif isinstance(exc, TimeoutError):
            error = f"no reply after {args.timeout:g} seconds"
        elif isinstance(exc, OSError):
            error = f"connection error: {type(exc).__name__}"
        else:
            error = f"unexpected error: {type(exc).__name__}"
        example.pop("outputs", None)
        case["failed"] = True
        case["error"] = error[:MAX_ERROR_CHARS]
    case["duration_ms"] = int((time.monotonic() - started) * 1000)
    return case


def write_line(case):
    # ASCII: no pipe encoding can break it. JSON decodes \uXXXX.
    line = json.dumps(case, ensure_ascii=True, separators=(",", ":")) + "\n"
    with write_lock:
        if STOP.is_set():
            return
        try:
            sys.stdout.write(line)
            sys.stdout.flush()
        except BrokenPipeError:  # The next program in the pipe has gone.
            STOP.set()
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def check_plain_http(args, parts):
    """Stop before a credential goes to another machine in clear text, unless --insecure is set."""
    credentials = any(CREDENTIAL_HEADER.search(name) for name in args.extra_headers)
    if not credentials or parts.scheme != "http" or is_loopback(parts.hostname):
        return
    if not args.insecure:  # The mb tool has the same flag name.
        fail_flags("refusing to send credentials over plain http to another machine. Use https, or pass --insecure")
    warn("WARNING: credentials go over plain http to a host that is not this machine, because of --insecure")


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="feed-http.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--url", required=True)
    p.add_argument("--body", default='{"message": "{{last_user_message}}"}')
    p.add_argument("--reply-path", default="reply")
    p.add_argument("--header", action="append", default=[], dest="headers")
    p.add_argument("--bearer-env")
    p.add_argument("--insecure", action="store_true")
    p.add_argument("--timeout", type=float, default=60.0)
    p.add_argument("--concurrency", type=int, default=1)
    args = p.parse_args(argv)
    parts = urllib.parse.urlsplit(args.url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        fail_flags("--url must be an http or https URL")
    if not args.timeout > 0:
        fail_flags("--timeout must be more than 0")
    if not 1 <= args.concurrency <= 16:
        fail_flags("--concurrency must be from 1 to 16")
    try:
        args.body = json.loads(args.body)
        fill(args.body, {"last_user_message": "", "messages": [], "benchmark_example_id": ""})
    except (ValueError, KeyError) as exc:
        fail_flags(f"--body is not valid JSON, or has an unknown {{{{placeholder}}}} ({type(exc).__name__})")
    args.extra_headers = {}
    for item in args.headers:
        name, sep, value = item.partition(":")
        name, value = name.strip(), value.strip()
        if not sep or not HEADER_NAME.fullmatch(name) or any(c in value for c in "\r\n\0"):
            fail_flags("--header must look like 'Name: value', with no line breaks")
        args.extra_headers[name] = value
    if args.bearer_env:
        token = os.environ.get(args.bearer_env, "")
        if not token or any(c in token for c in "\r\n\0"):
            fail_flags(f"the environment variable {args.bearer_env} is not set, or its value is not usable")
        args.extra_headers["Authorization"] = f"Bearer {token}"
    check_plain_http(args, parts)
    return args


def is_loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.rstrip(".").lower() == "localhost"


def main(argv=None):
    args = parse_args(argv)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    skipped = 0
    slots = threading.Semaphore(args.concurrency)
    pool = concurrent.futures.ThreadPoolExecutor(args.concurrency)

    def work(case, last):
        try:
            write_line(complete(args, case, last))
        finally:
            slots.release()

    try:
        for number, raw in enumerate(sys.stdin, 1):
            if STOP.is_set():
                break
            if not raw.strip():
                continue
            try:
                case, last = parse_case(raw)
            except ValueError as exc:
                skipped += 1
                warn(f"skipped input line {number}: {exc}")
                continue
            slots.acquire()
            pool.submit(work, case, last)
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        pool.shutdown(wait=True)  # Conversations that were accepted finish first.
    return 1 if skipped else 0


if __name__ == "__main__":
    sys.exit(main())
