"""``memee capture`` — zero-friction manual capture from anywhere.

The counterpart of the macOS "Send to Memee" service and the ``memee://record``
URL scheme, for the terminal: ``memee capture "text"`` or ``pbpaste | memee
capture``. It shares the title/tag conventions with the app so a captured note
looks the same whichever door it came through:

* title = first sentence/line, trimmed to ~80 chars; a title under the gate's
  10-char floor is prefixed ``"Captured: "`` instead of being rejected;
* content = the full text + a trailing ``Source: <label> · <ISO date>`` line;
* type ``observation``, tags ``captured`` (+ ``app:<slug>`` when a source app
  is named), realm left to the write-time classifier unless ``--realm`` pins it.

The write goes through exactly the path ``memee record`` uses — hard
blocklist → ``run_quality_gate`` → provenance stamp → realm classification
→ edition policy → tag index → audit — so nothing here re-implements the gate.
Provenance is ``source_agent="capture"`` (the surface, not the tool).
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable

import click

CAPTURE_TAG = "captured"
CAPTURE_AGENT = "capture"
CAPTURE_TYPE = "observation"
DEFAULT_SOURCE = "memee capture"

TITLE_MAX = 80
TITLE_MIN = 10  # mirrors quality_gate._validate_basic
TITLE_PREFIX = "Captured: "

_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+")
_WS_RE = re.compile(r"\s+")
_SLUG_STRIP_RE = re.compile(r"[^a-z0-9]+")


# ── conventions shared with the app ──


def derive_title(text: str) -> str:
    """First sentence of the first non-empty line, ≤ ``TITLE_MAX`` chars.

    Shorter than the gate's floor → ``"Captured: "`` prefix, so a two-word
    clipping is still recordable instead of bouncing off ``_validate_basic``.
    """
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    sentence = _SENTENCE_END_RE.split(first_line, maxsplit=1)[0] if first_line else ""
    title = _WS_RE.sub(" ", sentence).strip()
    if len(title) > TITLE_MAX:
        cut = title[:TITLE_MAX]
        # Prefer a word boundary when one is reasonably close.
        if " " in cut[TITLE_MAX // 2:]:
            cut = cut.rsplit(" ", 1)[0]
        title = cut.rstrip(" ,;:-") + "…"
    if len(title) < TITLE_MIN:
        title = f"{TITLE_PREFIX}{title}".rstrip()
    return title


def source_line(source: str, when: datetime | None = None) -> str:
    """The trailing provenance line appended to every captured body."""
    stamp = (when or datetime.now(timezone.utc)).replace(microsecond=0)
    return f"Source: {source or DEFAULT_SOURCE} · {stamp.isoformat()}"


def app_slug(name: str) -> str:
    """``"Google Chrome"`` → ``google-chrome`` (same rule as the app's ``app:`` tag)."""
    slug = _SLUG_STRIP_RE.sub("-", (name or "").strip().lower()).strip("-")
    return slug or "unknown"


def normalize_tags(tags: Iterable[str]) -> list[str]:
    """Lower-case, whitespace → ``-``, dedupe, order-preserving.

    Same fold ``tag_index.sync_memory_tags`` applies, done up front so the
    JSON column matches the index and ``captured``/``Captured`` cannot land
    twice.
    """
    out: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        for part in str(raw or "").split(","):
            tag = _WS_RE.sub("-", part.strip().lower())
            if tag and tag not in seen:
                seen.add(tag)
                out.append(tag)
    return out


def capture_tags(extra: Iterable[str] = (), source_app: str | None = None) -> list[str]:
    tags = [CAPTURE_TAG]
    if source_app:
        tags.append(f"app:{app_slug(source_app)}")
    return normalize_tags([*tags, *extra])


# ── the write ──


@dataclass
class CaptureResult:
    status: str  # recorded | merged | rejected
    memory_id: str | None = None
    title: str = ""
    issues: list[str] = field(default_factory=list)
    staged: bool = False

    @property
    def ok(self) -> bool:
        return self.status in ("recorded", "merged")

    @property
    def handle(self) -> str:
        return f"[mem:{self.memory_id[:8]}]" if self.memory_id else ""


def capture_memory(
    session,
    text: str,
    *,
    title: str | None = None,
    realm: str | None = None,
    tags: Iterable[str] = (),
    stage: bool = False,
    source: str | None = None,
    memory_type: str = CAPTURE_TYPE,
) -> CaptureResult:
    """Record ``text`` as a captured observation through the normal record path.

    Mirrors ``cli.record`` step for step (hard blocklist, gate, dedup-merge,
    provenance, classification, policy, tag index, audit). Never raises for a
    gate verdict — the verdict *is* the result.
    """
    from memee import plugins
    from memee.engine.quality_gate import merge_duplicate, run_quality_gate
    from memee.engine.tag_index import sync_memory_tags
    from memee.provenance import stamp
    from memee.storage.audit import ACTION_RECORD, log_event
    from memee.storage.models import Memory
    from memee.storage.realms import is_hard_blocked
    from memee.storage.staging import STATUS_ACTIVE, STATUS_STAGED

    body = (text or "").strip()
    if not body:
        return CaptureResult(status="rejected", issues=["Nothing to capture (empty text)"])

    final_title = (title or "").strip() or derive_title(body)
    content = f"{body}\n\n{source_line(source or DEFAULT_SOURCE)}"
    tag_list = capture_tags(tags, source_app=source)

    if is_hard_blocked(f"{final_title}\n{content}"):
        return CaptureResult(
            status="rejected",
            title=final_title,
            issues=[
                "content contains identity-document, criminal/immigration, "
                "or credential material that Memee never stores"
            ],
        )

    gate = run_quality_gate(
        session, final_title, content, tag_list, memory_type, source="human"
    )

    if not gate.accepted and gate.merged:
        existing = session.get(Memory, gate.merged_id)
        if existing is not None:
            merge_duplicate(
                session, existing, content, tag_list,
                new_title=final_title, similarity=gate.dedup_similarity,
            )
            session.commit()
            return CaptureResult(
                status="merged", memory_id=existing.id, title=existing.title,
            )

    if not gate.accepted:
        return CaptureResult(
            status="rejected", title=final_title, issues=list(gate.issues),
        )

    memory = Memory(
        type=memory_type,
        title=final_title,
        content=content,
        tags=tag_list,
        confidence_score=gate.initial_confidence,
        source_type=gate.source_type,
        quality_score=gate.quality_score,
        status=STATUS_STAGED if stage else STATUS_ACTIVE,
        realm=realm,
    )
    stamp(memory, agent=CAPTURE_AGENT)
    plugins.call("on_record", memory)
    ok, reason = plugins.check_write_allowed(memory, session)
    if not ok:
        return CaptureResult(
            status="rejected", title=final_title, issues=[reason or "realm not allowed"],
        )
    session.add(memory)
    session.flush()
    sync_memory_tags(session, memory)
    log_event(session, ACTION_RECORD, memory, actor_agent=CAPTURE_AGENT)
    session.commit()

    return CaptureResult(
        status="recorded", memory_id=memory.id, title=final_title,
        issues=list(gate.issues), staged=stage,
    )


# ── CLI ──


def _read_text(text: str | None) -> str:
    if text is not None and text.strip():
        return text
    stdin = click.get_text_stream("stdin")
    if stdin.isatty():
        return ""
    return stdin.read()


@click.command("capture")
@click.argument("text", required=False)
@click.option("--title", default=None, help="Override the derived title.")
@click.option(
    "--realm", type=click.Choice(["professional", "personal", "project"]),
    default=None, help="Pin the realm. Omit to auto-classify from content.",
)
@click.option("--tags", "-t", default="", help="Extra comma-separated tags.")
@click.option("--source", default=None, help="Where the text came from (app name).")
@click.option(
    "--stage", "staged", is_flag=True,
    help="Land in the staging pen instead of live circulation.",
)
def capture(text, title, realm, tags, source, staged):
    """Capture TEXT (or stdin) as a memory — `pbpaste | memee capture`."""
    from memee.storage.database import get_session, init_db

    body = _read_text(text)
    if not body.strip():
        click.echo("Nothing to capture: pass TEXT or pipe it on stdin.", err=True)
        sys.exit(1)

    session = get_session(init_db())
    try:
        result = capture_memory(
            session, body, title=title, realm=realm, tags=[tags] if tags else [],
            stage=staged, source=source,
        )
    finally:
        session.close()

    if result.status == "merged":
        click.echo(f"Merged into existing: {result.title} {result.handle}")
        return
    if result.status == "recorded":
        suffix = " [staged]" if result.staged else ""
        click.echo(f"Saved to Memee — {result.title}{suffix} {result.handle}")
        for issue in result.issues:
            click.echo(f"  Warning: {issue}")
        return

    click.echo("Not saved: " + "; ".join(result.issues or ["rejected"]), err=True)
    sys.exit(1)
