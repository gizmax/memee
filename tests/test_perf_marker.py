"""The default run deselects wall-clock benchmarks; ``-m perf`` selects them."""

from __future__ import annotations

import tomllib
from pathlib import Path

from tests import perf_budget

ROOT = Path(__file__).resolve().parent.parent


def test_default_run_deselects_perf():
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]
    assert '-m "not perf"' in cfg["addopts"]
    assert any(m.startswith("perf:") for m in cfg["markers"])


def test_benchmarks_carry_the_marker():
    for rel, needle in [
        ("tests/test_benchmarks.py", "@pytest.mark.perf\nclass TestRawPerformance"),
        ("tests/test_perf_simulation.py", "@pytest.mark.perf\nclass TestBulkPerformance"),
        ("tests/test_fts_trigger.py", "@pytest.mark.perf\ndef test_counter_bumps_are_fast"),
        ("tests/test_perf_stress.py", "pytestmark = pytest.mark.perf"),
    ]:
        assert needle in (ROOT / rel).read_text(), rel


def test_budget_is_only_enforced_on_a_perf_run(monkeypatch):
    monkeypatch.delenv(perf_budget.ENV, raising=False)
    perf_budget.assert_within_budget(999.0, 1.0)  # off by default: no raise
    monkeypatch.setenv(perf_budget.ENV, "1")
    try:
        perf_budget.assert_within_budget(999.0, 1.0)
    except AssertionError as exc:
        assert "budget" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("budget not enforced with MEMEE_PERF_BUDGETS=1")
