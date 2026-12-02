"""Shared wiring for every case's checks. Lives under cases/ on purpose: only a case's agent/ directory
is ever given to the agent, so nothing here (or in a case's tests/) is ever visible to it."""

from pathlib import Path

import pytest


def pytest_addoption(parser):
    parser.addoption("--outputs-dir", default="outputs", help="Directory holding outputs/<case>/<sample>/")


def pytest_generate_tests(metafunc):
    """Run every check once per sample found under outputs/<case>/."""
    if "sample" not in metafunc.fixturenames:
        return
    case = Path(metafunc.module.__file__).parent.parent.name  # cases/<case>/tests/test_*.py
    case_outputs = Path(metafunc.config.getoption("--outputs-dir")).resolve() / case
    samples = sorted((p for p in case_outputs.glob("*") if p.is_dir()), key=lambda p: int(p.name))
    metafunc.parametrize("sample", samples, ids=[f"{case}-{p.name}" for p in samples])


# --- readable failures --------------------------------------------------------------------------
# pytest's assertion rewriting prints every sub-expression it evaluated, and CI runs with -vv, which turns off its
# truncation. A check like `"x" in _text(resource)` then dumps the whole rendered resource, and a failing fixture
# dumps the whole list of resources too. This keeps what says *what* failed (the check, the assert line, the first
# line of its message) and drops the data dumps, so a failure reads as a sentence instead of a diff of two structures.

MAX_LINE = 240
_NOISE = ("E        +  where", "E         +  where", "E        +  and", "E         +  and")


def _clip(line, limit=MAX_LINE):
    return line if len(line) <= limit else line[: limit - 1] + "… (+%d chars)" % (len(line) - limit + 1)


def _tidy_entry(entry):
    entry.reprfuncargs = None  # the "rendered = [...]" lines: every fixture value, dumped in full
    entry.lines = [_clip(line) for line in entry.lines if not line.lstrip().startswith(_NOISE)]


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.when != "call" or not report.failed or not hasattr(report.longrepr, "reprtraceback"):
        return
    for entry in getattr(report.longrepr.reprtraceback, "reprentries", []):
        if hasattr(entry, "lines"):
            _tidy_entry(entry)
    crash = getattr(report.longrepr, "reprcrash", None)
    if crash is not None:
        crash.message = _clip(crash.message.splitlines()[0] if crash.message else "")
