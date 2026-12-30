"""Start the sample programs as the child processes of a test, with the interpreter that runs the tests."""

import subprocess


def run_argv(argv: list[str], **kwargs) -> subprocess.CompletedProcess:
    """`subprocess.run` for a command line that the test builds from fixed words and its own paths."""
    return subprocess.run(argv, **kwargs)


def popen_argv(argv: list[str], **kwargs) -> subprocess.Popen:
    """`subprocess.Popen` for a command line that the test builds from fixed words and its own paths."""
    return subprocess.Popen(argv, **kwargs)
