"""Fixtures for the sample tests."""

import json
from types import SimpleNamespace

import pytest
from sample_helpers import AgentServer, load_script
from sdk_contract import check_captured


@pytest.fixture
def agent_server():
    servers = []

    def make(handler=None):
        def echo(info):
            message = json.loads(info["body"])["message"]
            return 200, {"Content-Type": "application/json"}, json.dumps({"reply": f"echo: {message}"}).encode()

        servers.append(AgentServer(handler or echo))
        return servers[-1]

    yield make
    for s in servers:
        s.close()


@pytest.fixture
def cap():
    """A fresh copy of the script with a fake clock. Output goes to `cap.printed`."""
    m = load_script("capture-otlp")
    m.args = SimpleNamespace(quiet_seconds=10.0)
    m.clock = [1000.0]
    m.now = lambda: m.clock[0]
    m.printed = []
    m.emit = m.printed.append
    yield m
    for sample in m.printed:
        check_captured(sample)  # Every sample a test makes is one the SDK accepts.
