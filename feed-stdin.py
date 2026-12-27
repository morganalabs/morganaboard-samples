#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
# Install: nothing. This script uses only the Python standard library.
r"""feed-stdin.py - give each benchmark conversation to a command on your machine.

Run the whole pipe:

  mb monitor run --monitor <id> --pull \
    | python feed-stdin.py --cmd "my-agent --flag" \
    | mb monitor run --monitor <id> --send

Reads one conversation (JSON) per line on stdin. For each one it starts your command, writes the
last user message to the command's stdin, and reads the agent message from the command's stdout.
It writes the same line to stdout with the agent message added.

  --cmd 'my-agent --flag'  The command to run (required). No shell is used: the text is split
                           like a shell would split it, then started directly. Pipes, quotes
                           that expand and $VARIABLES do not work. Use a wrapper script for those.
  --timeout SECONDS        Kill the command after this time (default 60).
  --concurrency N          Commands at the same time, 1 to 16 (default 1).
  --pass-env NAME          Give your command this environment variable. Repeat for more.
                           The command gets no other secrets: only PATH, HOME, LANG, LC_ALL and
                           TMPDIR, plus the names you pass and the benchmark mark below.
                           Names that start with MB_ are refused: they belong
                           to the mb tool, and MB_TOKEN is your MorganaBoard token.

One command for each conversation, on purpose. A long running program that answers line by line
is not supported: each answer would depend on how that program buffers its output, and the script
could not tell where one answer ends. For that, write your own feed script (see the README).

What your command must do:
  - Read stdin until end of input. It is the last user message only, as plain UTF-8 text.
    Each conversation starts its own command.
  - Write the agent message to stdout as plain text, not JSON. All of stdout is the message.
    The script does not change it: a line break at the end stays, and print() adds one.
  - Exit with code 0. Output can stay in your buffer until then: the script reads until the
    command ends. A command that is killed (timeout) loses what it did not flush, and fails.
  - Do not leave a program running that holds stdout. The script waits 1 second for the end of
    the output after your command ends, then stops the programs that the command started.
A non-zero exit, a timeout, no output or only line breaks, or more than 1,000,000 bytes of
output marks the conversation as failed. You can write to stderr: it is dropped, because it can hold
conversation text. There is no channel for metadata. For that, write your own feed script.

Benchmark traffic: your command also gets MORGANABOARD_BENCHMARK_EXAMPLE_ID and OTEL_RESOURCE_ATTRIBUTES
(with mb.benchmark_example_id). An OpenTelemetry SDK puts the resource
attribute on its spans by itself, and capture-otlp.py drops them. If your agent builds its spans another
way, or logs conversations, it must use these variables to keep this traffic out of your samples.
Exit codes: 0 ok, 1 some input lines were skipped, 2 bad flags.
"""

import argparse
import concurrent.futures
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

MAX_OUTPUT_BYTES = 1_000_000
MAX_ERROR_CHARS = 300
READ_GRACE = 1.0  # After the command ends, wait this long for the end of its output.
SAFE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")
SAFE_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
STOP = threading.Event()
write_lock = threading.Lock()


def warn(text):
    print(f"feed-stdin: {text}", file=sys.stderr, flush=True)


def fail_flags(text):
    warn(text)
    sys.exit(2)


def kill(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # The command and the programs it started.
    except (AttributeError, ProcessLookupError, PermissionError):
        proc.kill()


def marker_env(case_id, env):
    """Mark the run as benchmark traffic. A command gets no HTTP header, so the mark is in its environment."""
    attributes = (env.get("OTEL_RESOURCE_ATTRIBUTES"), f"mb.benchmark_example_id={case_id}")
    return {
        "MORGANABOARD_BENCHMARK_EXAMPLE_ID": case_id,
        "OTEL_RESOURCE_ATTRIBUTES": ",".join(filter(None, attributes)),  # An OpenTelemetry SDK reads it by itself.
    }


def read_output(proc, output):
    """Collect the stdout of the command in `output`. Runs in its own thread, and closes the pipe."""
    with proc.stdout as stdout:
        while len(output) <= MAX_OUTPUT_BYTES and (chunk := stdout.read1(65536)):
            output += chunk  # What has arrived is kept, even if the end never comes.
    if len(output) > MAX_OUTPUT_BYTES:
        kill(proc)


def run_command(args, case_id, message):
    """Run the command once. Return the agent message. Raise RuntimeError with a short text."""
    env = {name: os.environ[name] for name in SAFE_ENV + tuple(args.pass_env) if name in os.environ}
    env.update(marker_env(case_id, env))
    try:
        proc = subprocess.Popen(  # noqa: S603 - no shell: the list comes from --cmd
            args.cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        stdin = proc.stdin
        assert stdin is not None
    except OSError as exc:
        raise RuntimeError(f"command could not start: {type(exc).__name__}") from None

    def feed():
        try:
            stdin.write(message.encode("utf-8"))
            stdin.close()
        except OSError:  # The command did not read its input.
            pass

    output, timed_out = bytearray(), False
    reader = threading.Thread(target=read_output, args=(proc, output), daemon=True)
    reader.start()
    threading.Thread(target=feed, daemon=True).start()
    try:
        try:
            code = proc.wait(args.timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill(proc)
            code = proc.wait()
        # A program that the command started can still hold stdout: then the end of the output does not come.
        reader.join(READ_GRACE)
    finally:
        kill(proc)  # Nothing the command started stays behind.
    reader.join(READ_GRACE)
    if len(output) > MAX_OUTPUT_BYTES:
        raise RuntimeError(f"the command wrote more than {MAX_OUTPUT_BYTES} bytes")
    if timed_out:
        raise RuntimeError(f"command timed out after {args.timeout:g} seconds")
    if code != 0:
        raise RuntimeError(f"command exited with code {code}")
    if reader.is_alive():  # It left the process group of the command, so it was not stopped.
        raise RuntimeError("a program that the command started still holds its output")
    text = output.decode("utf-8", errors="replace")  # The answer is passed on as the command wrote it.
    if not text.strip("\r\n"):
        raise RuntimeError("the command wrote no message")
    return text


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
    """Run the command. Return the case with the agent message, or marked failed. Never raise."""
    started = time.monotonic()
    try:
        message = run_command(args, case["id"], last)
        case["example"]["outputs"] = {
            "response": message,
            "environment": {"user_time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
        }
        case["failed"] = False
    except Exception as exc:  # One bad run must never drop the conversation.
        error = str(exc) if isinstance(exc, RuntimeError) else f"unexpected error: {type(exc).__name__}"
        case["example"].pop("outputs", None)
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


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="feed-stdin.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--cmd", required=True)
    p.add_argument("--timeout", type=float, default=60.0)
    p.add_argument("--concurrency", type=int, default=1)
    p.add_argument("--pass-env", action="append", default=[])
    args = p.parse_args(argv)
    try:
        args.cmd = shlex.split(args.cmd)
    except ValueError as exc:
        fail_flags(f"--cmd cannot be split: {exc}")
    if not args.cmd:
        fail_flags("--cmd is empty")
    if not args.timeout > 0:
        fail_flags("--timeout must be more than 0")
    if not 1 <= args.concurrency <= 16:
        fail_flags("--concurrency must be from 1 to 16")
    for name in args.pass_env:
        if not ENV_NAME.fullmatch(name):
            fail_flags("--pass-env needs an environment variable name")
        if name.upper().startswith("MB_"):
            fail_flags("--pass-env never passes an MB_ name: those are for mb, and MB_TOKEN is your MorganaBoard token")
    return args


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
