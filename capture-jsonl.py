#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
# Install: nothing. This script uses only the Python standard library.
r"""capture-jsonl.py - turn the conversation log of your agent into MorganaBoard samples.

Run the whole pipe:

  tail -F agent-log.jsonl \
    | python capture-jsonl.py --user-field user --agent-field agent --id-field id --skip-if benchmark \
    | mb monitor capture --monitor <id>

Reads one JSON object per line on stdin, for example
{"user": "How do I reset my password?", "agent": "Open Settings.", "time": "2026-01-01T10:00:00Z"}
Writes one sample per line: the user message, the agent message and the time. A sample holds one user
turn: it has no earlier messages.

  --user-field PATH   Where the user message is (default user). A path is dot separated and can
                      hold list numbers, for example request.messages.0.text
  --agent-field PATH  Where the agent message is (default agent).
  --time-field PATH   Where the time is (default time). Use an ISO time with a UTC offset
                      (2026-01-01T10:00:00Z or +02:00) or a Unix time in seconds. A time with no
                      offset is refused: the server would read it as UTC and may be wrong.
  --id-field PATH     Optional. Use this value as the sample id. A sample with an id is stored
                      once, even if the line comes twice.
  --skip-if PATH      Optional. Skip a line when this field is there and not empty. Use it to keep
                      benchmark traffic out of your samples: have your agent write a field when the
                      request has the header X-MorganaBoard-Benchmark-Example-Id (from feed-http.py) or
                      the variable MORGANABOARD_BENCHMARK_EXAMPLE_ID (from feed-stdin.py), and name it here.

What your agent must do: write one log line for each finished conversation, with the user message, the
agent message and a time that has a UTC offset (or a Unix time).

A bad line is skipped with a warning (the warning never shows the content). The exit code is
then 1 at the end. Exit codes: 0 ok, 1 some lines were skipped, 2 bad flags.
"""

import argparse
import json
import re
import signal
import sys
from datetime import datetime, timezone

MAX_LINE_BYTES = 1024 * 1024  # `mb monitor capture` skips a longer line.
MAX_UNIX_SECONDS = 253_402_300_799
# Date, time, fraction (dropped: a sample keeps whole seconds), offset. Python 3.10 reads fewer forms than this.
ISO_TIME = re.compile(r"(\d{4}-\d\d-\d\d[Tt ]\d\d:\d\d(?::\d\d)?)(?:[.,]\d+)?(?:([Zz])|([+-]\d\d):?(\d\d)?)?")


def warn(text):
    print(f"capture-jsonl: {text}", file=sys.stderr, flush=True)


def pick(data, path):
    """Follow a dot path. Return None when a step is missing."""
    for step in path.split("."):
        if isinstance(data, list) and step.isdigit() and int(step) < len(data):
            data = data[int(step)]
        elif isinstance(data, dict) and step in data:
            data = data[step]
        else:
            return None
    return data


def utc_time(value):
    """Return the time as 2026-01-01T10:00:00Z. Raise ValueError with a clear reason."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("the time is missing or is not a text or a number")
    if isinstance(value, str):
        text = value.strip()
        parts = ISO_TIME.fullmatch(text)
        if parts:  # Rewrite to the one form that each Python version reads.
            moment_text, zulu, hours, minutes = parts.groups()
            offset = "+00:00" if zulu else f"{hours}:{minutes or '00'}" if hours else ""
            text = moment_text + offset
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            raise ValueError("the time is not an ISO time") from None
        if moment.tzinfo is None:
            raise ValueError("the time has no UTC offset: add Z or +hh:mm")
    elif 0 <= value <= MAX_UNIX_SECONDS:
        moment = datetime.fromtimestamp(value, timezone.utc)
    else:
        raise ValueError("the Unix time is out of range")
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_sample(args, raw):
    """Return the sample for one input line, or None to skip it on purpose. Raise ValueError for a bad line."""
    try:
        data = json.loads(raw)
    except ValueError:
        raise ValueError("not JSON") from None
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    if args.skip_if and pick(data, args.skip_if):
        return None
    user, agent = pick(data, args.user_field), pick(data, args.agent_field)
    if not isinstance(user, str) or not user.strip():
        raise ValueError(f"no text at --user-field {args.user_field}")
    if not isinstance(agent, str):
        raise ValueError(f"no text at --agent-field {args.agent_field}")
    sample = {
        "inputs": {"messages": [{"role": "user", "content": user}]},
        "outputs": {"response": agent, "environment": {"user_time": utc_time(pick(data, args.time_field))}},
    }
    if args.id_field:
        sample_id = pick(data, args.id_field)
        if not isinstance(sample_id, (str, int)) or isinstance(sample_id, bool) or not str(sample_id):
            raise ValueError(f"no usable value at --id-field {args.id_field}")
        sample = {"id": str(sample_id), **sample}
    # ASCII: no pipe encoding can break it. JSON decodes \uXXXX.
    line = json.dumps(sample, ensure_ascii=True, separators=(",", ":"))
    if len(line) >= MAX_LINE_BYTES:
        raise ValueError("the sample is longer than 1 MiB")
    return line


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="capture-jsonl.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--user-field", default="user")
    p.add_argument("--agent-field", default="agent")
    p.add_argument("--time-field", default="time")
    p.add_argument("--id-field")
    p.add_argument("--skip-if")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    skipped = ignored = 0
    try:
        for number, raw in enumerate(sys.stdin, 1):
            if not raw.strip():
                continue
            try:
                line = make_sample(args, raw)
            except ValueError as exc:
                skipped += 1
                warn(f"skipped input line {number}: {exc}")
                continue
            if line is None:
                ignored += 1
                continue
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
    except (KeyboardInterrupt, SystemExit):
        pass
    except BrokenPipeError:  # The next program in the pipe has gone.
        sys.stdout = None
    if ignored:
        warn(f"{ignored} line(s) left out because of --skip-if")
    return 1 if skipped else 0


if __name__ == "__main__":
    sys.exit(main())
