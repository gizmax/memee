"""Shared test fixtures for Memee."""

import os
import tempfile
from pathlib import Path

import pytest

# Use in-memory or temp DB for tests
os.environ["MEMEE_DB_PATH"] = str(Path(tempfile.mkdtemp()) / "test_memee.db")

# Force sentence-transformers / HuggingFace into offline mode for tests.
# Without this, the first test that touches embeddings triggers a
# ~80 MB model download (or times out if the network is throttled).
# With offline mode: if the model is cached locally it's used, otherwise
# the loader fails fast and vector search degrades gracefully to BM25+tags.
# Set BEFORE importing memee modules so no background loader is kicked off.
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("HF_DATASETS_OFFLINE", "1")
for _k in ("MEMEE_SESSION", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
    os.environ.pop(_k, None)  # the suite is often run from inside an agent
os.environ.setdefault("MEMEE_EMBED_WARMUP", "0")  # no background model loads in tests

# The real HOME, captured before any fixture redirects it. Used both to
# relocate home-derived module constants (below) and to keep the *read-only*
# HuggingFace model cache pointing at the real machine cache.
REAL_HOME = Path(os.path.expanduser("~"))

from memee.storage.database import get_engine, get_session, init_db
from memee.storage.models import Organization


@pytest.fixture
def db_engine(tmp_path):
    """Create a fresh test database."""
    db_path = tmp_path / "test.db"
    os.environ["MEMEE_DB_PATH"] = str(db_path)
    engine = init_db(get_engine(db_path))
    return engine


@pytest.fixture
def session(db_engine):
    """Create a DB session with a default organization."""
    session = get_session(db_engine)
    org = Organization(name="test-org")
    session.add(org)
    session.commit()
    yield session
    session.close()


@pytest.fixture
def org(session):
    """Return the test organization."""
    return session.query(Organization).filter_by(name="test-org").first()


# ── Test-time isolation of $HOME ────────────────────────────────────────
#
# A dozen modules derive paths from ``Path.home()`` (``~/.memee/...``,
# ``~/.claude/settings.json``, ``~/Library/LaunchAgents``). Without a
# redirect, running the suite writes into the developer's real home. Two
# flavours of that dependency exist and both need covering:
#
#   1. *Lazy* — ``Path.home()`` called inside a function (``bar/state.py``,
#      ``bar/launcher.py``, ``bar/app.py``, ``engine/calibration.py``,
#      ``cli.py``, ``adapters/cmam.py``, ``engine/reranker.py``). Patching
#      ``$HOME`` is enough: ``Path.home()`` reads it on every call.
#
#   2. *Import-time constants* — ``digest.CACHE_PATH``,
#      ``onboarding.MARKER_PATH``, ``update_check.CACHE_PATH``,
#      ``session_ledger.CACHE_PATH``, ``engine.packs.LEDGER_PATH`` and the
#      ``Path.home()`` literals baked into ``doctor.AI_TOOLS``. These froze
#      the real home the moment the module was imported (collection time,
#      before any fixture runs), so ``$HOME`` alone does nothing — the
#      constants themselves have to be repointed.
#
# The fixture below does both, per test. It deliberately does *not* redirect
# the HuggingFace cache: that store is read-only for the suite (offline mode
# is forced above) and pointing it at a tmp dir would silently disable the
# embeddings model and the cross-encoder, changing search behaviour.

# (module dotted name, attribute) pairs frozen at import time from $HOME.
_HOME_BOUND_CONSTANTS = (
    ("memee.digest", "CACHE_PATH"),
    ("memee.onboarding", "MARKER_PATH"),
    ("memee.update_check", "CACHE_PATH"),
    ("memee.session_ledger", "CACHE_PATH"),
    ("memee.engine.packs", "LEDGER_PATH"),
)


def _relocate(path: Path, old_home: Path, new_home: Path) -> Path:
    """Re-root ``path`` from ``old_home`` onto ``new_home`` (no-op if outside)."""
    try:
        return new_home / Path(path).relative_to(old_home)
    except ValueError:
        return Path(path)


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path, monkeypatch):
    """Point ``$HOME`` — and every home-derived module constant — at tmp_path.

    Tests that set ``$HOME`` themselves (``test_bar.py``,
    ``test_session_ledger.py``, ``test_seed_pack_resolution.py``) keep
    working: their ``monkeypatch.setenv``/``importlib.reload`` runs after
    this fixture and simply overrides the redirect with another tmp path.
    """
    import sys

    # NB: not ``tmp_path / "home"`` — several test files already claim that
    # name with a bare ``.mkdir()`` (no ``exist_ok``) for their own HOME
    # fixtures, and colliding here would raise FileExistsError in setup.
    fake_home = tmp_path / "isolated-home"
    fake_home.mkdir(parents=True, exist_ok=True)

    # Keep the HF model cache on the real machine cache — the suite only
    # reads it, and losing it would flip reranker/embeddings behaviour.
    if not os.environ.get("HF_HOME") and not os.environ.get("HF_HUB_CACHE"):
        monkeypatch.setenv("HF_HOME", str(REAL_HOME / ".cache" / "huggingface"))

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))  # Windows equivalent
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(fake_home / ".local" / "share"))
    monkeypatch.setenv("XDG_STATE_HOME", str(fake_home / ".local" / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(fake_home / ".cache"))

    for mod_name, attr in _HOME_BOUND_CONSTANTS:
        mod = sys.modules.get(mod_name)
        # Not imported yet → its constant will be computed under the patched
        # $HOME on first import, so there is nothing to fix up.
        if mod is None or not hasattr(mod, attr):
            continue
        monkeypatch.setattr(
            mod, attr, _relocate(getattr(mod, attr), REAL_HOME, fake_home)
        )

    # ``doctor.AI_TOOLS`` bakes ~/.claude, ~/Library/Application Support/…
    # into a list of dicts. Rewrite the Path values in a copy.
    doctor = sys.modules.get("memee.doctor")
    if doctor is not None and hasattr(doctor, "AI_TOOLS"):
        relocated = [
            {
                k: (_relocate(v, REAL_HOME, fake_home) if isinstance(v, Path) else v)
                for k, v in tool.items()
            }
            for tool in doctor.AI_TOOLS
        ]
        monkeypatch.setattr(doctor, "AI_TOOLS", relocated)

    yield fake_home


# ── Test-time isolation of the pack-install ledger ──────────────────────
#
# The ledger normally lives at ``~/.memee/packs.json`` and is appended to
# every time ``install_pack`` succeeds. Individual pack tests already
# monkeypatch ``LEDGER_PATH``, but a forgotten patch (or a test that
# imports through a side path — REPL, ``python -c``, IDE runner) silently
# pollutes the developer's real ledger. We saw this happen.
#
# The autouse fixture below makes that impossible: every test, in every
# file, gets ``memee.engine.packs.LEDGER_PATH`` repointed at a per-test
# ``tmp_path``. Existing per-test ``monkeypatch.setattr`` calls keep
# working — they just override the redirect with another tmp_path, which
# is also fine.


@pytest.fixture(autouse=True)
def _isolate_pack_ledger(tmp_path, monkeypatch):
    """Redirect ``memee.engine.packs.LEDGER_PATH`` to a per-test tmp file.

    Belt-and-suspenders default isolation. Without this, any test (or
    fixture) that calls ``install_pack`` without an explicit patch would
    write to the developer's real ``~/.memee/packs.json``.
    """
    # Importing the engine module here (lazily) avoids loading SQLAlchemy
    # for tests that never touch packs — keeps suite startup fast.
    try:
        import memee.engine.packs as _packs
    except ImportError:
        # Engine missing in some minimal environments — nothing to patch.
        yield
        return
    fake = tmp_path / "test-ledger" / "packs.json"
    fake.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_packs, "LEDGER_PATH", fake)
    yield


@pytest.fixture(scope="session", autouse=True)
def _ledger_leak_guard():
    """Fail the suite if any test wrote to the real ``~/.memee/packs.json``.

    Snapshots size + mtime at session start; checks again at session end.
    A drift means *something* bypassed the autouse fixture above — that's
    a regression we want loud. The guard skips when no real ledger exists
    yet (fresh checkout, CI sandbox).
    """
    real = Path.home() / ".memee" / "packs.json"
    before: tuple | None = None
    if real.exists():
        st = real.stat()
        before = (st.st_size, st.st_mtime_ns)

    yield

    if before is None:
        # No real ledger before the run. If one appeared, that's a leak.
        if real.exists():
            raise AssertionError(
                f"Test suite created a real ledger at {real}. "
                "Some test bypassed the _isolate_pack_ledger autouse fixture. "
                "Check for direct imports of LEDGER_PATH or for tests that "
                "construct paths relative to Path.home() directly."
            )
        return
    if not real.exists():
        # Existed before, gone now — the suite deleted it. Loud.
        raise AssertionError(
            f"Test suite removed the real ledger at {real}. "
            "Refuse to assume it's safe — restore from backup."
        )
    st = real.stat()
    after = (st.st_size, st.st_mtime_ns)
    if after != before:
        raise AssertionError(
            f"Test suite modified the real ledger at {real} "
            f"(size/mtime changed from {before} to {after}). "
            "A test bypassed the _isolate_pack_ledger autouse fixture."
        )


def pytest_configure(config):
    """A perf run (``-m perf`` / ``-m "perf or …"``) also enforces the
    wall-clock budgets of the long functional simulations — see
    ``tests/perf_budget.py``. The default run (``-m "not perf"``) does not."""
    import re

    expr = (config.getoption("markexpr", "") or "").strip()
    selects_perf = bool(re.search(r"(?<!not )\bperf\b", expr))
    if selects_perf:
        os.environ.setdefault("MEMEE_PERF_BUDGETS", "1")
