"""Write-time realm/sensitivity classification — captured centrally, not at
the callsites.

A memory is created through many doors: the CLI (`record`/`warn`/`decide`), the
MCP tools, the REST `POST /memories`, the SessionEnd transcript miner, the dream
loop's auto-split, the Anthropic Memory-Tool adapter, historical import. F1
classification (infer ``realm`` + ``sensitivity`` from the content) used to live
in ``plugins.call("on_record", …)`` — called from only three of those doors. The
rest stored the column defaults ``realm='professional'`` / ``sensitivity=
'internal'``, so a personal or confidential memory recorded through the REST API
or minted automatically by the SessionEnd hook silently persisted as *shareable*
and leaked into every other agent's briefing and search.

The guarantee "personal stays private" is only worth something if it holds for
the door nobody remembered to instrument. So classification lives on
``Session.before_flush`` — anything that puts a ``Memory`` in ``session.new``
gets classified before it is written, with no callsite importing this module.

Idempotent by construction: :func:`plugins.classify_memory` only fills a
``realm``/``sensitivity`` that is still ``None`` (SQLAlchemy column defaults
apply at flush, so "unset" reads as ``None`` here), so the three paths that
already call ``on_record`` see no change, and any path that set the realm
explicitly (historical import) is respected.

Ordering mirrors ``storage.revisions``: :func:`install` re-runs
``concurrency._install_session_hooks()`` first so the ``BEGIN IMMEDIATE`` upgrade
always dispatches ahead of this listener, then registers ours. Classification
reads nothing from the DB, so its position relative to the revisions snapshot
does not matter.

Kill switch: ``MEMEE_AUTOCLASSIFY=0`` disables the listener for a process
(bulk tooling that sets realms itself) without uninstalling anything.
"""

from __future__ import annotations

import logging
import os

from sqlalchemy import event
from sqlalchemy.orm import Session

logger = logging.getLogger("memee.storage.classification")


def _enabled() -> bool:
    return os.environ.get("MEMEE_AUTOCLASSIFY", "1") not in ("0", "off", "false", "no")


def _before_flush(session: Session, flush_context, instances) -> None:
    """Classify every brand-new Memory this flush is about to write."""
    if not _enabled():
        return
    from memee.storage.models import Memory

    try:
        created = [o for o in session.new if isinstance(o, Memory)]
    except Exception:  # pragma: no cover — defensive
        return
    if not created:
        return

    from memee import plugins

    for memory in created:
        try:
            # Fills realm/sensitivity ONLY when still None — respects an
            # explicit choice (import) and is a no-op for on_record callers.
            plugins.classify_memory(memory)
        except Exception as exc:  # noqa: BLE001 — classification must not sink a write
            logger.debug("auto-classify skipped: %s", exc)
            # Fail CLOSED, not open. A classifier bug must not persist an
            # unclassified memory as the shareable column defaults
            # (professional/internal) — for a privacy product that is a silent
            # leak. When the fields are still unset, stamp the most private
            # realm/sensitivity so the router withholds it until a human
            # re-classifies. Only touches genuinely-unset fields (an explicit
            # import choice is preserved).
            try:
                from memee.storage.realms import Realm, Sensitivity

                if getattr(memory, "realm", None) is None:
                    memory.realm = Realm.PERSONAL.value
                if getattr(memory, "sensitivity", None) is None:
                    memory.sensitivity = Sensitivity.CONFIDENTIAL.value
            except Exception:  # pragma: no cover — never sink the write
                pass


_installed = False


def install() -> None:
    """Register the class-level classification listener exactly once."""
    global _installed
    if _installed:
        return
    from memee.storage import concurrency

    concurrency._install_session_hooks()
    event.listen(Session, "before_flush", _before_flush)
    _installed = True
