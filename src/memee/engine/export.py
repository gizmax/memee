"""Export the knowledge base to portable Markdown or CSV (plan 4.6).

``memee export --format md|csv`` dumps memories for archival, review, or
hand-off to a system that isn't an MCP client. Unlike the CMAM bridge (which
targets a Claude-visible store and redacts + reshapes) this is a faithful,
whole-record export: every field an operator would want to diff or grep,
including provenance (``source_agent``, ``updated_at``), confidence, and the
memory's graph edges (contradicts / part_of / supersedes / …).

Both writers pull the same rows and the same edge map, so the Markdown
front-matter and the CSV columns carry identical facts in two shapes.
"""

from __future__ import annotations

import csv
import io
from collections import defaultdict

from sqlalchemy.orm import Session

from memee.storage.models import Memory, MemoryConnection
from memee.storage.staging import active_memories


def _iso(dt) -> str:
    return dt.isoformat() if dt is not None else ""


def _fetch_memories(
    session: Session,
    *,
    memory_type: str | None = None,
    include_staged: bool = False,
) -> list[Memory]:
    from memee.storage.brains import active_brain

    # Scope to the active brain — `memee export` dumps to a shareable file, and
    # dumping every brain's memories into it is a cross-brain leak. (Realm is not
    # filtered: this is the owner exporting their own memory locally, the same
    # stance as `memee show` on your own personal row.)
    q = active_brain(session.query(Memory))
    if not include_staged:
        q = active_memories(q)
    if memory_type:
        q = q.filter(Memory.type == memory_type)
    return q.order_by(Memory.created_at.asc()).all()


def _edge_map(session: Session) -> dict[str, list[str]]:
    """``{memory_id: ["contradicts -> abcd1234", ...]}`` over both directions."""
    out: dict[str, list[str]] = defaultdict(list)
    rows = session.query(
        MemoryConnection.source_id,
        MemoryConnection.target_id,
        MemoryConnection.relationship_type,
    ).all()
    for src, tgt, rtype in rows:
        out[src].append(f"{rtype} -> {(tgt or '')[:8]}")
        # Record the inbound view too so a child/target lists its parent/source.
        out[tgt].append(f"{rtype} <- {(src or '')[:8]}")
    return out


def _links_for(edge_map: dict[str, list[str]], memory_id: str) -> list[str]:
    return sorted(set(edge_map.get(memory_id, [])))


def export_markdown(
    session: Session,
    *,
    memory_type: str | None = None,
    include_staged: bool = False,
) -> str:
    """Render the corpus as one Markdown document, one section per memory."""
    memories = _fetch_memories(
        session, memory_type=memory_type, include_staged=include_staged
    )
    edge_map = _edge_map(session)
    parts: list[str] = [
        "# Memee export",
        "",
        f"{len(memories)} memories.",
        "",
    ]
    for m in memories:
        links = _links_for(edge_map, m.id)
        parts.append("---")
        parts.append(f"id: {m.id}")
        parts.append(f"type: {m.type}")
        parts.append(f"maturity: {m.maturity}")
        parts.append(f"confidence: {float(m.confidence_score or 0.0):.4f}")
        parts.append(f"tags: {', '.join(m.tags or [])}")
        parts.append(f"source_agent: {m.source_agent or ''}")
        parts.append(f"source_model: {m.source_model or ''}")
        parts.append(f"updated_at: {_iso(m.updated_at or m.created_at)}")
        parts.append(f"has_conflict: {bool(getattr(m, 'has_conflict', False))}")
        if links:
            parts.append("links:")
            for link in links:
                parts.append(f"  - {link}")
        else:
            parts.append("links: []")
        parts.append("---")
        parts.append(f"## {m.title}")
        parts.append("")
        parts.append((m.content or "").strip())
        parts.append("")
    return "\n".join(parts) + "\n"


def export_csv(
    session: Session,
    *,
    memory_type: str | None = None,
    include_staged: bool = False,
) -> str:
    """Render the corpus as CSV — one row per memory, links joined by ``;``."""
    memories = _fetch_memories(
        session, memory_type=memory_type, include_staged=include_staged
    )
    edge_map = _edge_map(session)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "id", "type", "maturity", "title", "tags", "confidence",
        "source_agent", "source_model", "updated_at", "has_conflict",
        "links", "content",
    ])
    for m in memories:
        links = _links_for(edge_map, m.id)
        writer.writerow([
            m.id,
            m.type,
            m.maturity,
            m.title or "",
            ", ".join(m.tags or []),
            f"{float(m.confidence_score or 0.0):.4f}",
            m.source_agent or "",
            m.source_model or "",
            _iso(m.updated_at or m.created_at),
            "1" if getattr(m, "has_conflict", False) else "0",
            "; ".join(links),
            (m.content or "").replace("\r\n", "\n"),
        ])
    return buf.getvalue()


def export_memories(
    session: Session,
    fmt: str = "md",
    *,
    memory_type: str | None = None,
    include_staged: bool = False,
) -> str:
    """Dispatch on format string. ``md``/``markdown`` or ``csv``."""
    fmt = (fmt or "md").lower()
    if fmt in ("md", "markdown"):
        return export_markdown(
            session, memory_type=memory_type, include_staged=include_staged
        )
    if fmt == "csv":
        return export_csv(
            session, memory_type=memory_type, include_staged=include_staged
        )
    raise ValueError(f"unknown export format {fmt!r}; use 'md' or 'csv'")
