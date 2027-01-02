"""Decompose consolidated import blobs into atomic memories.

``memee import chatgpt|claude … --cluster`` folds a whole topic (a client, a
project, a recurring theme) into ONE "consolidated" memory — see
:func:`memee.engine.import_cluster.fold_cluster_content` (deterministic) and
:func:`memee.engine.import_history._llm_synthesize_cluster` (local LLM). The
body is a skeleton of sections::

    Consolidated topic "Contoso Brand" — synthesis of 107 conversations imported from history.

    Key decisions:
    - Contoso's CX positioning goal: 'When you say Contoso, CX must be …'
    - …

    Key facts:            (LLM path only)
    Lessons:              (LLM path only)

    Recurring themes:     (deterministic path)
    - brand (×14)
    - contoso (×14)

    Representative conversations:
    - <a title>

That shape is great as an archive and terrible as knowledge: a word-bag with
a hundred distinct terms matches almost any BM25 query, so the blob surfaces
at the top of ``memee brief --task "fix the failing test"`` with 85 %
confidence, and nobody can act on a 107-conversation synthesis as a bullet.

This module splits one blob into atomic children — one ``decision`` per
"Key decisions" bullet, one ``pattern`` per "Key facts" bullet, one
``lesson`` per "Lessons" bullet — recorded through the same gated import write
path the importer itself uses, linked back with ``part_of`` edges (the plan
4.5 auto-split convention: ``source=parent, target=child``), and turns the
parent into a navigable index (``[mem:<id8>] title`` lines, tag ``index``).
The "Recurring themes" word-bag and the "Representative conversations" list
are never memories; the strongest themes may become a few tags on the
children. :mod:`memee.engine.router` refuses to render a ``consolidated`` /
``index`` row as a knowledge bullet, so the children are what a briefing
shows from now on.

Every write is brain-scoped, staged rows are never touched, each blob is one
SAVEPOINT (an error rolls back that blob and the run continues), and the run
is idempotent: an ``index`` parent (or one that already has ``part_of``
children) is skipped and existing child titles are never minted twice.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from memee.storage.models import MaturityLevel, Memory, MemoryConnection

logger = logging.getLogger(__name__)

__all__ = [
    "CONSOLIDATED_TAG",
    "INDEX_TAG",
    "DERIVED_TAG",
    "KNOWLEDGE_SECTIONS",
    "NON_KNOWLEDGE_SECTIONS",
    "Statement",
    "DecomposeResult",
    "DecomposeSummary",
    "has_consolidated_skeleton",
    "parse_consolidated",
    "find_consolidated",
    "decompose_memory",
    "decompose_all",
]

# ── Markers ─────────────────────────────────────────────────────────────────
#
# These mirror what the importer writes and must stay in lock-step with it:
#   * import_history._llm_synthesize_cluster → ``_section("Key decisions", …)``,
#     ``_section("Key facts", …)``, ``_section("Lessons", …)`` and the header
#     ``Consolidated topic "<label>" — synthesis of <N> conversations …``;
#   * import_cluster.fold_cluster_content → ``Recurring themes:`` (bullets
#     ``- word (×N)``), ``Representative conversations:`` and the header
#     ``Consolidated topic "<label>" — recurring across <N> conversations …``.
# The importer tags every such row ``consolidated`` (+ ``import``,
# ``import:<source>``, optionally ``project:<name>`` / ``project``).

CONSOLIDATED_TAG = "consolidated"
INDEX_TAG = "index"
DERIVED_TAG = "derived"

#: Section heading → memory type of the atomic children minted from it.
#: "Key facts" mint as ``pattern`` (not ``observation``): the router's Layer 1
#: renders only ``pattern`` rows as knowledge bullets, and a durable fact is
#: exactly what a briefing should be able to show.
KNOWLEDGE_SECTIONS: dict[str, str] = {
    "Key decisions": "decision",
    "Key facts": "pattern",
    "Lessons": "lesson",
}

#: Sections that are navigation / statistics, never knowledge.
NON_KNOWLEDGE_SECTIONS: tuple[str, ...] = (
    "Recurring themes",
    "Representative conversations",
)

_THEMES_SECTION = "Recurring themes"

_HEADER_RE = re.compile(
    r'^Consolidated topic\s+"(?P<label>[^"\n]*)"\s+[—-]+\s+'
    r"(?:synthesis of|recurring across)\s+(?P<n>\d+)\s+conversations",
    re.M,
)
_SECTION_HEAD_RE = re.compile(r"^(?P<head>[A-Z][A-Za-z ]{2,40}):\s*$")
_BULLET_RE = re.compile(r"^\s*[-*•]\s+(?P<text>\S.*)$")
_THEME_RE = re.compile(r"^(?P<word>[^\W\d_]+)(?:\s*\(×(?P<n>\d+)\))?$")

#: Title length ceiling for a child; longer statements are cut at a clause.
MAX_TITLE_CHARS = 120
#: Themes that may become tags on the children — capped and count-gated so
#: the word-bag never rides along wholesale.
MAX_THEME_TAGS = 3
MIN_THEME_COUNT = 2
#: A blob never yields more children than this (a runaway LLM answer, a
#: malformed section) — the same ceiling the plan 4.5 split uses.
MAX_CHILDREN = 12
#: Children are import-derived hypotheses: parent confidence × the gate's
#: import multiplier, clamped so they are neither auto-deprecation fodder nor
#: a free ride on the cluster's size.
CHILD_CONFIDENCE_MULTIPLIER = 0.6
CHILD_CONFIDENCE_MIN = 0.3
CHILD_CONFIDENCE_MAX = 0.6

_ACTOR = "memee-decompose"

_TRUTHY = {"1", "true", "yes", "on"}


# ── Data ────────────────────────────────────────────────────────────────────


@dataclass
class Statement:
    """One atomic statement lifted out of a blob."""

    text: str
    memory_type: str  # decision | pattern | lesson (see KNOWLEDGE_SECTIONS)
    section: str

    @property
    def title(self) -> str:
        return _title_from_statement(self.text)


@dataclass
class DecomposeResult:
    """What happened to ONE blob."""

    parent_id: str
    parent_title: str
    planned: list[Statement] = field(default_factory=list)
    theme_tags: list[str] = field(default_factory=list)
    minted_ids: list[str] = field(default_factory=list)
    merged: int = 0
    rejected: int = 0
    already_present: int = 0
    skipped: bool = False
    reason: str = ""
    error: str | None = None
    used_llm: bool = False

    @property
    def minted(self) -> int:
        return len(self.minted_ids)


@dataclass
class DecomposeSummary:
    blobs: int = 0
    decomposed: int = 0
    skipped: int = 0
    failed: int = 0
    minted: int = 0
    merged: int = 0
    rejected: int = 0
    dry_run: bool = False
    results: list[DecomposeResult] = field(default_factory=list)

    def digest(self) -> list[str]:
        out = []
        for r in self.results:
            if r.error:
                out.append(f"DECOMPOSE FAILED: '{r.parent_title}' — {r.error}")
            elif not r.skipped and (r.minted or self.dry_run):
                verb = "would split" if self.dry_run else "split"
                n = len(r.planned) if self.dry_run else r.minted
                out.append(f"DECOMPOSE: {verb} '{r.parent_title}' → {n} atomic memories")
        return out


# ── Parsing ─────────────────────────────────────────────────────────────────


def has_consolidated_skeleton(content: str | None) -> bool:
    """True if ``content`` carries the importer's consolidation skeleton —
    the ``Consolidated topic "…"`` header or at least one known section head
    on a line of its own."""
    if not content:
        return False
    if _HEADER_RE.search(content):
        return True
    known = set(KNOWLEDGE_SECTIONS) | set(NON_KNOWLEDGE_SECTIONS)
    for line in content.splitlines():
        m = _SECTION_HEAD_RE.match(line.strip())
        if m and m.group("head").strip() in known:
            return True
    return False


def parse_consolidated(content: str) -> tuple[dict[str, list[str]], str, int | None]:
    """Split a blob body into ``{section_head: [bullet, …]}``.

    Returns ``(sections, label, conversation_count)``. Only bullets under a
    known head are collected; continuation lines (a wrapped bullet) are folded
    into the preceding bullet. Text outside any known section is ignored.
    """
    sections: dict[str, list[str]] = {}
    label = ""
    n_conv: int | None = None
    hm = _HEADER_RE.search(content or "")
    if hm:
        label = hm.group("label").strip()
        try:
            n_conv = int(hm.group("n"))
        except ValueError:  # pragma: no cover — regex guarantees digits
            n_conv = None

    known = set(KNOWLEDGE_SECTIONS) | set(NON_KNOWLEDGE_SECTIONS)
    current: str | None = None
    for raw in (content or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        hmatch = _SECTION_HEAD_RE.match(line.strip())
        if hmatch:
            head = hmatch.group("head").strip()
            current = head if head in known else None
            if current is not None:
                sections.setdefault(current, [])
            continue
        if current is None:
            continue
        bm = _BULLET_RE.match(line)
        if bm:
            sections[current].append(bm.group("text").strip())
        elif sections[current]:
            # Wrapped continuation of the previous bullet.
            sections[current][-1] = f"{sections[current][-1]} {line.strip()}"
    return sections, label, n_conv


_TITLE_LEADIN_WORDS = frozenset(
    "the a an of to for in on at is are was were and or with by as that this "
    "which approach response contact via from into vs versus than between".split()
)


def _clean_cut(head: str) -> str:
    """Back a candidate title off dangling fragments.

    Seen on the real brain: ``…crisis (awarded store's owner became
    problematic), the approach`` (cut at the colon after a lead-in) and
    ``NTL's PR agency is Brightside (contact`` (word-boundary cut inside a
    parenthesis). An unclosed ``(`` drops the parenthetical; a trailing
    lead-in word backs off to the previous word boundary.
    """
    t = head.rstrip(" ,;:–—")
    if t.count("(") > t.count(")"):
        t = t[: t.rfind("(")].rstrip(" ,;:–—")
    for _ in range(4):
        last = t.rsplit(" ", 1)[-1].lower().strip(",;:")
        if last in _TITLE_LEADIN_WORDS and " " in t:
            t = t.rsplit(" ", 1)[0].rstrip(" ,;:–—")
        else:
            break
    return t


def _title_from_statement(text: str) -> str:
    """The statement itself, trimmed to a one-line title.

    Long statements are cut at the first sentence end past a short prefix,
    else at a clause boundary (semicolon, colon, dash), else at the last
    word boundary under :data:`MAX_TITLE_CHARS`; the cut is then cleaned of
    dangling parentheses and lead-in words (:func:`_clean_cut`).
    """
    t = re.sub(r"\s+", " ", text or "").strip()
    t = t.strip("*_ ").rstrip(".")
    if len(t) <= MAX_TITLE_CHARS:
        return t
    head = t[:MAX_TITLE_CHARS]
    for pattern in (r"[.;!?]\s", r":\s|\s[–—]\s"):
        for m in re.finditer(pattern, head):
            if m.start() >= 20:
                candidate = _clean_cut(head[: m.start()])
                if len(candidate) >= 20:
                    return candidate
                break
    cut = head.rfind(" ")
    if cut < 20:
        cut = MAX_TITLE_CHARS
    candidate = _clean_cut(head[:cut])
    return (candidate if len(candidate) >= 20 else head[:cut].rstrip(" ,;:–—")) + "…"


def _theme_tags(sections: dict[str, list[str]]) -> list[str]:
    """The strongest recurring themes as tags — count-gated and capped."""
    out: list[str] = []
    for bullet in sections.get(_THEMES_SECTION, []):
        m = _THEME_RE.match(bullet.strip())
        if not m:
            continue
        word = m.group("word").lower()
        n = int(m.group("n") or 1)
        if n < MIN_THEME_COUNT or len(word) < 4:
            continue
        if word not in out:
            out.append(word)
        if len(out) >= MAX_THEME_TAGS:
            break
    return out


def _statements_heuristic(sections: dict[str, list[str]]) -> list[Statement]:
    out: list[Statement] = []
    for head, mtype in KNOWLEDGE_SECTIONS.items():
        for bullet in sections.get(head, []):
            text = re.sub(r"\s+", " ", bullet).strip()
            if text:
                out.append(Statement(text=text, memory_type=mtype, section=head))
    return out


# ── Optional local-LLM extraction ───────────────────────────────────────────

_LLM_SYSTEM = (
    "You extract atomic, durable statements from a consolidated topic summary. "
    "Return ONLY a JSON object with three arrays of strings: "
    '{"decisions": [...], "facts": [...], "lessons": [...]}. '
    "Each string is ONE self-contained statement (one decision, fact or lesson) "
    "in the language of the source, including its WHY/WHEN when the source "
    "gives one. Ignore word lists, term frequencies and conversation titles. "
    "Return empty arrays when the text holds no durable knowledge."
)


def _statements_llm(parent_title: str, content: str) -> list[Statement] | None:
    """Ask the local OpenAI-compatible endpoint for atomic statements.

    Returns ``None`` on ANY failure (endpoint down, unparseable reply, empty
    answer) so the caller falls back to the heuristic splitter — a nightly or
    CLI run never depends on a model being up.
    """
    try:
        from memee.engine.llm_extract import chat_completion, extract_json

        messages = [
            {"role": "system", "content": _LLM_SYSTEM},
            {
                "role": "user",
                "content": f"Topic: {parent_title}\n\n{(content or '')[:12_000]}",
            },
        ]
        reply = chat_completion(messages)
        obj = extract_json(reply)
        if not isinstance(obj, dict):
            return None
        out: list[Statement] = []
        for key, head in (
            ("decisions", "Key decisions"),
            ("facts", "Key facts"),
            ("lessons", "Lessons"),
        ):
            mtype = KNOWLEDGE_SECTIONS[head]
            items = obj.get(key) or []
            if not isinstance(items, list):
                continue
            for it in items:
                text = re.sub(r"\s+", " ", str(it or "")).strip()
                if text:
                    out.append(Statement(text=text, memory_type=mtype, section=head))
        return out or None
    except Exception as exc:  # noqa: BLE001 — any failure → heuristic
        logger.info("decompose: LLM extraction unavailable (%s); using heuristic", exc)
        return None


# ── Selection ───────────────────────────────────────────────────────────────


def _is_import_origin(memory: Memory) -> bool:
    tags = set(memory.tags or [])
    if "import" in tags or any(t.startswith("import:") for t in tags):
        return True
    return (memory.source_type or "") == "import"


def _existing_children(session: Session, parent: Memory) -> list[Memory]:
    rows = (
        session.query(Memory)
        .join(MemoryConnection, MemoryConnection.target_id == Memory.id)
        .filter(
            MemoryConnection.source_id == parent.id,
            MemoryConnection.relationship_type == "part_of",
        )
        .all()
    )
    return rows


def find_consolidated(
    session: Session, *, include_indexed: bool = False, limit: int | None = None,
) -> list[Memory]:
    """Circulating blobs in the active brain that the importer consolidated.

    A row qualifies when it carries the ``consolidated`` tag, or when it is
    import-origin (``import`` / ``import:*`` tag or ``source_type='import'``)
    and its body shows the consolidation skeleton. Brain-scoped through
    ``storage.brains.active_brain``, staged rows excluded through
    ``storage.staging.active_memories``, deprecated rows excluded. Parents
    already turned into an ``index`` are left out unless asked for.
    """
    from sqlalchemy import String, cast, or_

    from memee.storage.brains import active_brain
    from memee.storage.staging import active_memories

    # Cheap SQL prefilter so the nightly pass never table-scans a big brain in
    # Python: import-origin rows, or any row whose tag JSON mentions the marker.
    # The exact tag/skeleton test below is still the authority.
    prefilter = or_(
        Memory.source_type == "import",
        cast(Memory.tags, String).like(f'%"{CONSOLIDATED_TAG}"%'),
        cast(Memory.tags, String).like('%"import%'),
    )
    q = active_brain(active_memories(
        session.query(Memory).filter(
            Memory.maturity != MaturityLevel.DEPRECATED.value,
            prefilter,
        )
    )).order_by(Memory.created_at.asc(), Memory.id.asc())

    out: list[Memory] = []
    for m in q.all():
        if m.scope == "team":
            continue
        tags = set(m.tags or [])
        if INDEX_TAG in tags and not include_indexed:
            continue
        if CONSOLIDATED_TAG in tags:
            out.append(m)
        elif _is_import_origin(m) and has_consolidated_skeleton(m.content):
            out.append(m)
        if limit is not None and len(out) >= limit:
            break
    return out


# ── The split ───────────────────────────────────────────────────────────────


def _plan(parent: Memory, *, use_llm: bool) -> tuple[list[Statement], list[str], int | None, bool]:
    sections, _label, n_conv = parse_consolidated(parent.content or "")
    themes = _theme_tags(sections)
    statements: list[Statement] | None = None
    used_llm = False
    if use_llm:
        statements = _statements_llm(parent.title, parent.content or "")
        used_llm = statements is not None
    if statements is None:
        statements = _statements_heuristic(sections)

    # Dedup within the plan on normalised title; cap the fan-out.
    seen: set[str] = set()
    planned: list[Statement] = []
    for s in statements:
        key = _norm(s.title)
        if not key or key in seen:
            continue
        seen.add(key)
        planned.append(s)
        if len(planned) >= MAX_CHILDREN:
            break
    return planned, themes, n_conv, used_llm


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (s or "").lower())).strip()


def _child_tags(parent: Memory, themes: list[str]) -> list[str]:
    drop = {CONSOLIDATED_TAG, INDEX_TAG, "needs-review"}
    tags = [t for t in (parent.tags or []) if t and t not in drop]
    if DERIVED_TAG not in tags:
        tags.append(DERIVED_TAG)
    for t in themes:
        if t not in tags:
            tags.append(t)
    return tags


def _child_content(statement: Statement, parent: Memory, n_conv: int | None) -> str:
    origin = f"Origin: {parent.title}"
    if n_conv:
        origin += f", {n_conv} conversations"
    origin += " (imported, consolidated)."
    return f"{statement.text}\n\n{origin}"


def _import_source(parent: Memory) -> str:
    for t in parent.tags or []:
        if t.startswith("import:") and len(t) > 7:
            return t[7:]
    return "consolidated"


def _child_confidence(parent: Memory) -> float:
    base = float(parent.confidence_score or 0.5) * CHILD_CONFIDENCE_MULTIPLIER
    return max(CHILD_CONFIDENCE_MIN, min(CHILD_CONFIDENCE_MAX, base))


def decompose_memory(
    session: Session,
    memory: Memory,
    *,
    use_llm: bool = False,
    dry_run: bool = False,
    plan=None,
) -> DecomposeResult:
    """Split ONE consolidated blob into atomic children.

    Not transactional by itself — :func:`decompose_all` wraps each call in a
    SAVEPOINT. With ``dry_run=True`` nothing is written (no rows, no edges,
    no audit): the result only carries the plan.
    """
    from memee.engine.import_history import _record_consolidated_memory
    from memee.engine.tag_index import sync_memory_tags
    from memee.storage.audit import ACTION_EDIT, content_hash, log_event
    from memee.storage.realms import sensitivity_rank
    from memee.storage.revisions import revision_context

    res = DecomposeResult(parent_id=memory.id, parent_title=memory.title)
    tags = set(memory.tags or [])

    if INDEX_TAG in tags:
        res.skipped, res.reason = True, "already an index"
        return res
    existing = _existing_children(session, memory)
    if existing and CONSOLIDATED_TAG not in tags:
        res.skipped, res.reason = True, "already has part_of children"
        return res

    planned, themes, n_conv, used_llm = plan or _plan(memory, use_llm=use_llm)
    res.planned, res.theme_tags, res.used_llm = planned, themes, used_llm
    if not planned:
        res.skipped, res.reason = True, "no atomic statements found"
        return res
    if dry_run:
        return res

    from memee.plugins import check_write_allowed
    ok, why = check_write_allowed(memory, session)
    if not ok:
        res.skipped, res.reason = True, f"write not allowed: {why}"
        return res

    existing_titles = {_norm(c.title) for c in existing}
    child_tags = _child_tags(memory, themes)
    source = _import_source(memory)
    confidence = _child_confidence(memory)
    parent_sens_rank = sensitivity_rank(memory.sensitivity)

    children: list[Memory] = list(existing)
    for st in planned:
        if _norm(st.title) in existing_titles:
            res.already_present += 1
            continue
        verdict, child = _record_consolidated_memory(
            session, st.title, _child_content(st, memory, n_conv), list(child_tags),
            source=source,
            conversation_id=f"decompose:{memory.id[:8]}",
            active=True,
            confidence=confidence,
            evidence=1,
            memory_type=st.memory_type,
            realm_override=memory.realm,
        )
        if verdict == "merged":
            res.merged += 1
            continue
        if verdict != "recorded" or child is None:
            res.rejected += 1
            continue
        # Inherit what the gate cannot know from a partial body: namespace,
        # org, and never a LOWER sensitivity than the whole it came from.
        child.brain_id = memory.brain_id
        child.organization_id = memory.organization_id
        child.scope = memory.scope
        if sensitivity_rank(child.sensitivity) < parent_sens_rank:
            child.sensitivity = memory.sensitivity
        session.add(MemoryConnection(
            source_id=memory.id,
            target_id=child.id,
            relationship_type="part_of",
            strength=1.0,
        ))
        _copy_project_links(session, memory, child)
        existing_titles.add(_norm(st.title))
        children.append(child)
        res.minted_ids.append(child.id)

    if not res.minted_ids and not children:
        # Every statement was rejected/merged and nothing existed before —
        # leave the blob whole; there is no index to point at.
        return res

    # Parent → navigable index. Tags: keep ``consolidated`` (it is still the
    # import artefact) and add ``index``; the router hides both.
    before = memory.content or ""
    lines = [
        f"Decomposed into {len(children)} atomic memories"
        + (f" (from {n_conv} conversations)" if n_conv else "")
        + ":",
        "",
    ]
    for c in children:
        lines.append(f"- [mem:{c.id[:8]}] {c.title}")
    new_tags = list(memory.tags or [])
    if INDEX_TAG not in new_tags:
        new_tags.append(INDEX_TAG)
    with revision_context("decompose", actor=_ACTOR):
        memory.content = "\n".join(lines)
        memory.tags = new_tags
        session.flush()
    sync_memory_tags(session, memory)
    log_event(
        session, ACTION_EDIT, memory,
        before_hash=content_hash(before), actor_agent=_ACTOR,
    )
    session.flush()
    return res


def _copy_project_links(session: Session, parent: Memory, child: Memory) -> None:
    """A child belongs to the project(s) its parent was directly linked to.

    Two fixes here, both from the same 2026-09 live-DB audit (data-quality
    noise, part B):

      * **Only "home" links are copied** — ``relevance_score`` of ``None`` or
        ``1.0`` (a memory's own source project, or an earlier decompose copy).
        A *propagated* link (``engine.propagation.propagate_memory``, a
        fractional ``overlap / union`` score) is deliberately skipped: the
        child gets its own independent propagation pass based on its own
        tags once ``run_propagation_cycle`` next runs, which is the correct
        relevance decision for the child's actual content — copying the
        parent's (possibly since-corrected, possibly bookkeeping-tag-derived)
        propagated links verbatim was how a "consolidated" parent that had
        been propagated to every import-created project (shared ``import``
        tag, since fixed — see ``engine.propagation.NON_TOPICAL_TAGS``)
        stamped that same over-linking onto every one of its atomic children,
        permanently.
      * **The relevance score is preserved**, not silently reset — the old
        code always inserted a fresh ``ProjectMemory`` with no explicit
        ``relevance_score``, which took the column default of ``1.0``
        regardless of what the parent's link actually was. That "laundered"
        even a fractional propagated score into what looked exactly like a
        legitimate direct link on the child, making the two indistinguishable
        after the fact — the reason the repair for this had to key off the
        ``project:<name>`` provenance tag instead of the relevance score
        (see ``engine.propagation.audit_provenance_over_linked``).
    """
    try:
        from memee.storage.models import ProjectMemory

        links = session.query(ProjectMemory).filter_by(memory_id=parent.id).all()
        for link in links:
            score = link.relevance_score
            if score is not None and score < 1.0:
                continue  # propagated, not a home link — let the child earn its own
            exists = session.query(ProjectMemory).filter_by(
                project_id=link.project_id, memory_id=child.id).first()
            if exists is None:
                session.add(ProjectMemory(
                    project_id=link.project_id, memory_id=child.id,
                    relevance_score=score,
                ))
    except Exception:  # pragma: no cover — a broken link must not sink the split
        logger.debug("decompose: could not copy project links", exc_info=True)


def decompose_all(
    session: Session,
    *,
    use_llm: bool = False,
    dry_run: bool = False,
    limit: int | None = None,
    commit: bool = False,
) -> DecomposeSummary:
    """Decompose every consolidated blob in the active brain.

    One SAVEPOINT per blob: an error rolls back that blob's rows and edges
    and the run continues with the next one. Nothing is committed here — the
    caller (CLI, dream cycle) owns the outer transaction, so ``memee
    decompose`` commits once and ``dream`` keeps its single-transaction
    guarantee. With ``commit=True`` each blob is committed on its own, and the
    model is asked before the write starts.
    """
    summary = DecomposeSummary(dry_run=dry_run)
    blobs = find_consolidated(session, limit=limit)
    summary.blobs = len(blobs)
    for blob in blobs:
        if dry_run:
            res = decompose_memory(session, blob, use_llm=use_llm, dry_run=True)
        else:
            try:
                plan = None
                if use_llm and INDEX_TAG not in (blob.tags or []):
                    plan = _plan(blob, use_llm=True)
                with session.begin_nested():
                    res = decompose_memory(session, blob, use_llm=use_llm, plan=plan)
                if commit:
                    session.commit()
            except Exception as exc:  # noqa: BLE001 — per-blob isolation
                logger.warning("decompose: '%s' failed: %s", blob.title, exc)
                res = DecomposeResult(parent_id=blob.id, parent_title=blob.title,
                                      error=str(exc))
        summary.results.append(res)
        if res.error:
            summary.failed += 1
        elif res.skipped:
            summary.skipped += 1
        else:
            if dry_run or res.minted:
                summary.decomposed += 1
            summary.minted += res.minted
            summary.merged += res.merged
            summary.rejected += res.rejected
    return summary


def dream_llm_enabled() -> bool:
    """``MEMEE_DREAM_LLM=1`` lets the nightly pass call the local LLM."""
    return os.environ.get("MEMEE_DREAM_LLM", "").strip().lower() in _TRUTHY
