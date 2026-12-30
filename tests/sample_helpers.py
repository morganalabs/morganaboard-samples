"""Shared test helpers.

The scripts are single files with hyphens in their names: load them by path.
"""

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SAMPLES = Path(__file__).resolve().parent.parent
SCRIPT_NAMES = ["feed-http", "feed-stdin", "capture-jsonl", "capture-otlp"]
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def script_path(name: str) -> Path:
    return SAMPLES / f"{name}.py"


def load_script(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), script_path(name))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_case(last: str = "How do I refund?", case_id: str = "ab12cd34", **extra) -> dict:
    return {
        "id": case_id,
        "cycle_id": "cycle-1",
        "cycle_at": "2026-01-01T10:05:00Z",
        "track": "all",
        "benchmark_id": None,
        "last_user_message": last,
        "example": {
            "inputs": {
                "messages": [{"role": "user", "content": last}],
                "metadata": {"dimensions": {"topic": "refunds"}},
            }
        },
        **extra,
    }


def case_line(*args, **kwargs) -> str:
    return json.dumps(make_case(*args, **kwargs))


class AgentServer:
    """A local HTTP agent. `handler(request_info) -> (status, headers, body bytes)`. It records the requests."""

    def __init__(self, handler):
        self.requests = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                info = {"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body}
                info["raw_headers"] = list(self.headers.items())  # Keeps a header that is sent twice.
                outer.requests.append(info)
                status, headers, data = handler(info)
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/chat"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
