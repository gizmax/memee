"""Wall-clock budgets for functional tests that also time themselves.

The long simulations (NovaTech, TechCorp, …) check behaviour first and
time the run second. Their timing check fails on a busy machine (load
average in the hundreds) while the behaviour is fine, so it is only
enforced on a perf run: ``pytest -m perf`` (conftest sets the env var)
or ``MEMEE_PERF_BUDGETS=1`` explicitly. Pure benchmarks are not routed
through here — they carry ``@pytest.mark.perf`` and are deselected by
default (``addopts = -m "not perf"`` in pyproject.toml).
"""

from __future__ import annotations

import os

ENV = "MEMEE_PERF_BUDGETS"


def budgets_enabled() -> bool:
    return os.environ.get(ENV, "").strip().lower() in ("1", "true", "yes", "on")


def assert_within_budget(elapsed: float, limit: float, what: str = "run") -> None:
    if budgets_enabled():
        assert elapsed < limit, f"{what} took {elapsed:.1f}s, budget {limit:.0f}s"
