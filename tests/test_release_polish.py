"""Release-polish regressions for v2.5.0.

Two small guards that back the cosmetic fixes shipped in the release:

* the global sqlite3 datetime adapter/converter round-trips cleanly and
  without the Python 3.12+ ``DeprecationWarning``;
* the opt-in ``MEMEE_BASIC_LANGUAGE`` maturity map renders plain words only
  when enabled, and leaves the technical ladder untouched by default.
"""

from __future__ import annotations

import datetime
import sqlite3
import warnings

import memee  # noqa: F401  — import triggers adapter registration
from memee.engine import briefing


def test_sqlite_datetime_roundtrip_no_deprecation():
    """A datetime bound to sqlite3 stores + reads back with no warning."""
    con = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
    try:
        con.execute("CREATE TABLE t (d timestamp)")
        original = datetime.datetime(2026, 8, 29, 13, 45, 7, 123456)
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            con.execute("INSERT INTO t VALUES (?)", (original,))
            (restored,) = con.execute("SELECT d FROM t").fetchone()
    finally:
        con.close()

    assert isinstance(restored, datetime.datetime)
    assert restored == original


def test_sqlite_date_roundtrip_no_deprecation():
    con = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
    try:
        con.execute("CREATE TABLE t (d date)")
        original = datetime.date(2026, 8, 29)
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            con.execute("INSERT INTO t VALUES (?)", (original,))
            (restored,) = con.execute("SELECT d FROM t").fetchone()
    finally:
        con.close()

    assert isinstance(restored, datetime.date)
    assert restored == original


def test_sqlite_datetime_tzaware_normalized_to_utc():
    """Aware inputs land as naive UTC (space-separated ISO-8601)."""
    aware = datetime.datetime(
        2026, 8, 29, 15, 0, 0,
        tzinfo=datetime.timezone(datetime.timedelta(hours=2)),
    )
    con = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
    try:
        con.execute("CREATE TABLE t (d timestamp)")
        con.execute("INSERT INTO t VALUES (?)", (aware,))
        (restored,) = con.execute("SELECT d FROM t").fetchone()
    finally:
        con.close()
    assert restored == datetime.datetime(2026, 8, 29, 13, 0, 0)


def test_maturity_label_default_is_technical(monkeypatch):
    monkeypatch.delenv("MEMEE_BASIC_LANGUAGE", raising=False)
    for level in ("canon", "validated", "tested", "hypothesis", "deprecated"):
        assert briefing._maturity_label(level) == level


def test_maturity_label_basic_language_maps_plain_words(monkeypatch):
    monkeypatch.setenv("MEMEE_BASIC_LANGUAGE", "1")
    assert briefing._maturity_label("canon") == "proven"
    assert briefing._maturity_label("validated") == "confirmed"
    assert briefing._maturity_label("tested") == "tried once"
    assert briefing._maturity_label("hypothesis") == "new idea"
    assert briefing._maturity_label("deprecated") == "retired"
    # Unknown levels pass through unchanged.
    assert briefing._maturity_label("mystery") == "mystery"
