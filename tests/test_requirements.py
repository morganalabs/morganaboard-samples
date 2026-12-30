"""The test requirements hold what the scripts declare, and a script imports nothing else."""

import ast
import re
import sys
import tomllib
from pathlib import Path

import pytest
from sample_helpers import SCRIPT_NAMES, script_path

REQUIREMENTS = Path(__file__).resolve().parent / "requirements.txt"
IMPORT_TO_DISTRIBUTION = {"opentelemetry": "opentelemetry-proto", "google": "protobuf"}  # protobuf comes with it.


def declared(name: str) -> list[str]:
    text = script_path(name).read_text()
    match = re.search(r"# /// script\n((?:#.*\n)+?)# ///", text)
    assert match
    block = match.group(1)
    return tomllib.loads("\n".join(line[2:] if line.startswith("# ") else line[1:] for line in block.splitlines()))[
        "dependencies"
    ]


def package(requirement: str) -> str:
    return re.split(r"[<>=!~\[; ]", requirement, maxsplit=1)[0].lower()


def test_the_test_requirements_hold_every_script_dependency():
    lines = {line.strip() for line in REQUIREMENTS.read_text().splitlines()}
    union = {r for name in SCRIPT_NAMES for r in declared(name)}
    assert union <= lines


@pytest.mark.parametrize("name", SCRIPT_NAMES)
def test_each_script_imports_only_the_standard_library_and_its_own_dependencies(name):
    allowed = {package(r) for r in declared(name)}
    tree = ast.parse(script_path(name).read_text())
    for node in ast.walk(tree):
        modules = (
            [a.name for a in node.names]
            if isinstance(node, ast.Import)
            else [node.module or ""]
            if isinstance(node, ast.ImportFrom)
            else []
        )
        for module in modules:
            top = module.split(".")[0]
            if top in sys.stdlib_module_names or top == "__future__":
                continue
            assert IMPORT_TO_DISTRIBUTION.get(top, top) in allowed or top in allowed, f"{name} imports {module}"


@pytest.mark.parametrize("name", ["feed-http", "feed-stdin", "capture-jsonl"])
def test_stdlib_scripts_declare_no_dependencies(name):
    assert declared(name) == []
