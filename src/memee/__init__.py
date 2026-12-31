"""Memee — a personal memory hub across all your AI agents (Pro edition for teams)."""

import datetime as _datetime
import sqlite3 as _sqlite3

__version__ = "3.0.0"


def _register_sqlite_datetime_adapters() -> None:
    """Register explicit datetime<->text adapters/converters for sqlite3.

    Python 3.12 deprecated the built-in ``datetime``/``date`` adapters that
    sqlite3 used to apply implicitly; from 3.14 they emit a ``DeprecationWarning``
    on every bound datetime (hundreds per test run here). The documented fix is
    to register your own. We store timestamps as space-separated ISO-8601 in
    UTC — the exact format SQLAlchemy's SQLite ``DateTime`` bind processor also
    uses, so raw sqlite3 access and the ORM round-trip identically.

    Registration is process-global and idempotent, so calling it at import time
    (the earliest point any code touches the package) covers every connection
    the engine, the CLI, and the tests open. Timezone-aware inputs are converted
    to UTC and stored naive; naive inputs are assumed to already be UTC.
    """

    def _adapt_datetime(value: _datetime.datetime) -> str:
        if value.tzinfo is not None:
            value = value.astimezone(_datetime.timezone.utc).replace(tzinfo=None)
        return value.isoformat(sep=" ")

    def _adapt_date(value: _datetime.date) -> str:
        return value.isoformat()

    def _convert_datetime(value: bytes) -> _datetime.datetime:
        return _datetime.datetime.fromisoformat(value.decode())

    def _convert_date(value: bytes) -> _datetime.date:
        return _datetime.date.fromisoformat(value.decode())

    _sqlite3.register_adapter(_datetime.datetime, _adapt_datetime)
    _sqlite3.register_adapter(_datetime.date, _adapt_date)
    _sqlite3.register_converter("datetime", _convert_datetime)
    _sqlite3.register_converter("timestamp", _convert_datetime)
    _sqlite3.register_converter("date", _convert_date)


_register_sqlite_datetime_adapters()
