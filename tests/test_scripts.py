"""Checks that hold for every script: single file, PEP 723 block, honest docstring, size, and the mb line rules."""

import json
import re
import shlex
import sys

import pytest
from procs import run_argv
from pydantic import ValidationError
from sample_helpers import FIXTURES, SAMPLES, SCRIPT_NAMES, case_line, load_script, script_path
from sdk_contract import CapturedExample

# The limits keep each script small enough to read. Three are higher than 300:
# feed-stdin is 350: it reads the output in a thread, so a background program cannot hold it, and marks the command.
# feed-http is 350 for the whole-request timeout and the rule for credentials over plain http.
# capture-otlp is 750: it reads the message forms of eight instrumentations, and chunked HTTP bodies.
LIMITS = {"feed-http": 350, "feed-stdin": 350, "capture-jsonl": 300, "capture-otlp": 750}
STDLIB_ONLY = ["feed-http", "feed-stdin", "capture-jsonl"]
EXAMPLES = {  # Fixed words to run the docstring commands with.
    "feed-http": "feed-http.py",
    "feed-stdin": "feed-stdin.py",
    "capture-jsonl": "capture-jsonl.py",
    "capture-otlp": "capture-otlp.py",
}


@pytest.mark.parametrize("name", SCRIPT_NAMES)
def test_size_guard(name):
    lines = len(script_path(name).read_text().splitlines())
    assert lines <= LIMITS[name], (
        f"{name}.py has {lines} lines (limit {LIMITS[name]}). Simplicity is the point: "
        "a customer reads this whole file. Remove a feature before you raise the limit."
    )


@pytest.mark.parametrize("name", SCRIPT_NAMES)
def test_pep723_block_and_install_line(name):
    text = script_path(name).read_text()
    block = re.search(r"# /// script\n((?:#.*\n)+?)# ///", text)
    assert block, "no PEP 723 block"
    assert 'requires-python = ">=3.10"' in block.group(1) and "dependencies = [" in block.group(1)
    assert re.search(r"^# Install: ", text, re.M)


@pytest.mark.parametrize("name", SCRIPT_NAMES)
def test_docstring_first_example_parses_with_the_scripts_own_parser(name, monkeypatch):
    module = load_script(name)
    doc = module.__doc__ or ""
    assert len(doc.split('"""')[0].splitlines()) < 60
    joined = re.sub(r"\\\n\s*", " ", doc)
    command = next(line for line in joined.splitlines() if f"python {EXAMPLES[name]}" in line)
    command = command.split(f"python {EXAMPLES[name]}", 1)[1].split(" | ")[0]
    argv = shlex.split(command)
    for flag in ("--bearer-env", "--secret-env"):  # The example names a variable. Make it exist.
        if flag in argv:
            monkeypatch.setenv(argv[argv.index(flag) + 1], "x")
    args = module.parse_args(argv)
    assert args is not None


@pytest.mark.parametrize("name", SCRIPT_NAMES)
def test_help_prints_the_docstring(name):
    done = run_argv([sys.executable, str(script_path(name)), "--help"], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and "--" in done.stdout and "must do" in done.stdout


@pytest.mark.parametrize("name", STDLIB_ONLY)
def test_stdlib_scripts_run_help_with_nothing_installed(name):
    """`-I -S`: no site-packages, no user site, no environment. Only the standard library is left."""
    done = run_argv(
        [sys.executable, "-I", "-S", str(script_path(name)), "--help"], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("name", SCRIPT_NAMES)
def test_scripts_never_import_the_sdk(name):
    """The SDK is not public: a customer cannot install it. The tests use it, the scripts must not."""
    text = script_path(name).read_text()
    assert not re.search(r"^\s*(import|from)\s+(mb|morgana_bench)\b", text, re.M)
    assert not re.search(r"morgana[-_]bench", text.split('"""')[0])  # Not in the PEP 723 dependencies.


# ---- the line rules of `mb monitor run --send` ----


def accepted_by_send(line: str) -> bool:
    if len(line.encode()) > 1024 * 1024:
        return False
    try:
        data = json.loads(line)
    except ValueError:
        return False
    if not isinstance(data.get("id"), str) or not data["id"]:
        return False
    example = data.get("example") or {}
    has_outputs = example.get("outputs") is not None
    if not has_outputs and data.get("failed") is not True:
        return False
    duration = data.get("duration_ms")
    return duration is None or (isinstance(duration, int) and not isinstance(duration, bool) and duration >= 0)


def test_feed_lines_pass_the_send_rules_for_success_and_failure(agent_server):
    server = agent_server()
    lines = [case_line("ok", case_id="c1"), case_line("boom", case_id="c2")]
    http_out = run_argv(
        [sys.executable, str(script_path("feed-http")), "--url", server.url + "x"],
        input="\n".join(lines) + "\n",
        capture_output=True,
        text=True,
        timeout=60,
    )
    stdin_out = run_argv(
        [
            sys.executable,
            str(script_path("feed-stdin")),
            "--cmd",
            f"{sys.executable} {FIXTURES / 'fake_cli_agent.py'} stdin",
        ],
        input="\n".join(lines) + "\n",
        capture_output=True,
        text=True,
        timeout=60,
    )
    for done in (http_out, stdin_out):
        out = done.stdout.splitlines()
        assert len(out) == 2 and all(accepted_by_send(x) for x in out)
    assert accepted_by_send(stdin_out.stdout.splitlines()[0]) and not accepted_by_send('{"id": "x", "example": {}}')
    assert json.loads(stdin_out.stdout.splitlines()[1])["failed"] is True  # The "boom" case.


# ---- the line rules of `mb monitor capture` (`mb monitor capture --help`) ----

TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})")


def accepted_by_capture(line: str) -> bool:
    """The SDK model checks the shape. These are the rules of the CLI that the SDK does not cover."""
    if CapturedExample is None:
        pytest.skip("needs the SDK")
    if len(line.encode()) > 1024 * 1024:
        return False
    data = json.loads(line)
    try:
        CapturedExample.model_validate(data)
    except ValidationError:
        return False
    user_time = (data["outputs"].get("environment") or {}).get("user_time") if data.get("outputs") else None
    if isinstance(user_time, bool) or not (
        isinstance(user_time, (int, float)) or (isinstance(user_time, str) and TIME.fullmatch(user_time))
    ):
        return False  # The SDK also accepts a time without a UTC offset.
    if data.get("expectations"):
        return False
    for item in data.get("assessments") or []:
        if item.get("name") != "feedback" or item.get("value") not in (0, 1):
            return False
    return True


def test_capture_lines_pass_the_capture_rules():
    log = json.dumps({"user": "hi", "agent": "yo", "time": "2026-01-01T10:00:00+02:00"})
    done = run_argv(
        [sys.executable, str(script_path("capture-jsonl"))],
        input=log + "\n",
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert accepted_by_capture(done.stdout.strip())
    assert not accepted_by_capture(json.dumps({"inputs": {"messages": [{}]}, "outputs": {"response": "x"}}))


def test_capture_rules_reject_bad_lines():
    ok = {
        "inputs": {"messages": [{"role": "user", "content": "q"}]},
        "outputs": {"response": "r", "environment": {"user_time": "2026-01-01T10:00:00Z"}},
    }

    def with_assessment(name, value):
        item = {"name": name, "value": value, "source": {"source_type": "HUMAN"}}
        return json.dumps({**ok, "assessments": [item]})

    assert accepted_by_capture(json.dumps(ok))
    assert accepted_by_capture(with_assessment("feedback", 1))
    assert not accepted_by_capture(with_assessment("refusal", 1))
    assert not accepted_by_capture(with_assessment("feedback", 5))
    assert not accepted_by_capture(
        json.dumps({**ok, "assessments": [{"name": "feedback", "value": 1}]})
    )  # SDK: no source.
    assert not accepted_by_capture(json.dumps({**ok, "outputs": {"response": "r", "environment": {"user_time": True}}}))
    naive = {"response": "r", "environment": {"user_time": "2026-01-01T10:00:00"}}
    assert not accepted_by_capture(json.dumps({**ok, "outputs": naive}))  # The SDK accepts it. The CLI does not.


# ---- the README examples ----


def readme_commands():
    text = re.sub(r"\\\n\s*", " ", (SAMPLES / "README.md").read_text())
    for block in re.findall(r"```bash\n(.*?)```", text, re.S):
        for part in block.replace("\n", " | ").split(" | "):
            found = re.match(r"\s*python (\S+)\.py\s*(.*)", part)
            if found:
                yield found.group(1), shlex.split(found.group(2))


def test_the_readme_examples_parse_with_the_flags_of_each_script(monkeypatch):
    commands = dict(readme_commands())
    assert sorted(commands) == sorted(SCRIPT_NAMES)
    monkeypatch.setenv("AGENT_TOKEN", "x")
    for name, argv in commands.items():
        assert load_script(name).parse_args(argv) is not None


def test_the_capture_jsonl_example_keeps_benchmark_traffic_out_and_stores_a_line_once():
    argv = dict(readme_commands())["capture-jsonl"]
    assert "--skip-if" in argv and "--id-field" in argv
