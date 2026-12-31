"""Portable AI persona — prime a fresh agent so it works like it knows you.

Memee's wedge is one memory across every agent, on your own machine. The persona
export turns that memory into a single self-contained priming document: point a
brand-new agent (a fresh Claude, Codex, a local model on your own box) at it and
it behaves as if it had worked with you for a year — your identity and working
style, the principles you operate by, and the domain knowledge you've earned.

It is NOT a memory pack (that's ``engine/packs`` — a knowledge bundle for
install). A persona is *you*: identity-first prose an agent reads as system
priming, assembled from five layers, in the order a stranger needs them:

  1. ``## Who they are`` — profile facts (``engine/profile``);
  2. ``## How they write`` — the **voice card** (``engine/voice``), a style
     learned from the user's own prose in the store, so an agent asked to draft
     something in their name sounds like them and not like a model. Rendered
     only when there is enough of their own text to be honest about it;
  3. ``## What they're on now`` — the *present*: open ``ContextBlob`` handoffs
     and the newest episodes, as **pointers** (title + age), never bodies —
     the same discipline the router's Layer 0.6 applies, for the same reason:
     a stale handoff should cost one line, and ``memee context show`` fetches
     the rest;
  4. ``## How they work`` — decisions + anti-patterns that apply across
     projects (plus, for a per-project persona, that project's own), tested
     and above, most established first, capped (``MEMEE_PERSONA_PRINCIPLES_*``);
     one line when nothing qualifies;
  5. ``## What they know`` — top canon patterns + lessons, same scoping.

**Task routing.** One persona for "draft a client email" and one for "review
this Rust" is the same waste the smart router exists to prevent. Pass
``task=`` and layers 4 and 5 are selected by *relevance* through
``engine.search.search_memories`` — the same hybrid BM25 + vector stack, with
the brain/staging/realm scoping it already applies — instead of "top by
confidence". Identity and voice are never routed: who someone is does not
depend on what you asked them. Without a task the historical
confidence ordering is used unchanged, and a task that retrieves nothing falls
back to it too, so routing can only ever improve the selection.

Everything is scoped to the active brain, filtered through the F1 realm/
sensitivity chokepoint (professional + project by default; ``--include-personal``
opts your own private agents into the personal realm too), redacted for secrets/
PII, and token-budgeted so the block fits an agent's context — identity, voice
and the present survive a tight budget; domain knowledge is what gets trimmed.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from memee.storage.models import MaturityLevel, Memory, MemoryType

# A persona is priming context, not a data dump — keep it to a budget an agent
# can afford to carry in every request. Env-tunable for a richer export.
DEFAULT_PERSONA_TOKEN_BUDGET = 2000

# "What they're on now" is a glance at the present, not a work queue.
MAX_NOW_ITEMS = 5
MAX_NOW_CONTEXTS = 3

# Routing is only routing if it selects. Unrouted, the budget decides how much
# of the confidence-ordered canon fits; routed, the *ranker* decides, so the
# pools are cut to what a task can actually use.
ROUTED_PRINCIPLES = 12
ROUTED_KNOWLEDGE = 15

# Profile topics that name the user, tried in order, for the "You are working
# with <name>" header.
_NAME_TOPICS = ("name", "who i am", "who am i", "full name", "identity")

_PERSONA_MATURITIES = (
    MaturityLevel.CANON.value,
    MaturityLevel.VALIDATED.value,
)


def _persona_name(profile_facts: list) -> str:
    """The user's name from a profile fact, or a neutral fallback."""
    by_topic = {(f.topic or "").strip().lower(): (f.content or "").strip()
                for f in profile_facts}
    for topic in _NAME_TOPICS:
        if by_topic.get(topic):
            # Take the first line / clause — a name, not an essay.
            return by_topic[topic].splitlines()[0].strip()[:120]
    return "the user"


def _tokens(text: str) -> int:
    from memee.engine.router import _count_tokens
    return _count_tokens(text)


#: Over-fetch factor so that dropping rows that do not apply to this audience
#: (another project's, see ``engine.scope``) still leaves ``limit`` candidates.
_HOME_FILTER_OVERFETCH = 4

# ── "How they work" — operating principles, only where they apply ────────
#
# The section is loaded into every session of every project, so it lists
# only principles that apply across projects (``engine.scope``), plus — for a
# persona built for one project — that project's own. Tested-and-above come
# before hypotheses; hypotheses are not listed at all unless
# ``MEMEE_PERSONA_PRINCIPLES_MIN_MATURITY=hypothesis``. Capped by count and by
# tokens; with nothing that qualifies the section is one honest line.
PRINCIPLES_MAX_ITEMS = 12
PRINCIPLES_TOKEN_BUDGET = 600
PRINCIPLES_MIN_MATURITY = MaturityLevel.TESTED.value
_PRINCIPLE_CANDIDATES = 400

_RANK = {
    MaturityLevel.HYPOTHESIS.value: 0,
    MaturityLevel.TESTED.value: 1,
    MaturityLevel.VALIDATED.value: 2,
    MaturityLevel.CANON.value: 3,
}


def _env_int(name: str, default: int) -> int:
    import os

    try:
        v = int(os.environ.get(name, "").strip())
    except (TypeError, ValueError):
        return default
    return v if v > 0 else default


def principles_max_items() -> int:
    return _env_int("MEMEE_PERSONA_PRINCIPLES_MAX", PRINCIPLES_MAX_ITEMS)


def principles_token_budget() -> int:
    return _env_int("MEMEE_PERSONA_PRINCIPLES_TOKENS", PRINCIPLES_TOKEN_BUDGET)


def principles_min_maturity() -> str:
    import os

    v = os.environ.get("MEMEE_PERSONA_PRINCIPLES_MIN_MATURITY", "").strip().lower()
    return v if v in _RANK else PRINCIPLES_MIN_MATURITY


class _Audience:
    """Who the persona is for: everyone (global) or one project. Decides, per
    memory, whether it applies here — ``engine.scope.applies_here``, built once
    per persona so the registered-project names are read once."""

    def __init__(self, session: Session, project_path: str | None, task: str | None):
        from memee.engine.scope import registered_project_names

        self.session = session
        self.project_path = project_path or None
        self.home = _project_for_path(session, project_path) if project_path else None
        self.home_vocab = _home_vocab(self.home, task) if project_path else set()
        self.names = registered_project_names(session)

    def applies(self, memory: Memory) -> bool:
        from memee.engine.scope import applies_here

        try:
            return applies_here(
                self.session, memory, names=self.names, home=self.home,
                project_path=self.project_path, home_vocab=self.home_vocab,
            )
        except Exception:  # pragma: no cover - unknown scope stays out
            return False

    @property
    def home_label(self) -> str:
        if not self.project_path:
            return ""
        from pathlib import Path

        return (getattr(self.home, "name", None) or Path(self.project_path).name or "").strip()


def _project_for_path(session: Session, project_path: str | None):
    """The registered ``Project`` at ``project_path``, or ``None``.

    ``None`` covers both "no path given" and "given, but not registered" —
    the caller (``_Audience``) treats an unregistered path as a home all the
    same, exactly as ``router.smart_briefing``'s stay-home rule does: just one
    with no known stack/tag vocabulary of its own.
    """
    if not project_path:
        return None
    from pathlib import Path

    from memee.storage.models import Project

    try:
        abs_path = str(Path(project_path).resolve())
    except Exception:
        abs_path = project_path
    # Registered as given or as resolved (a symlinked /tmp resolves elsewhere).
    return (
        session.query(Project)
        .filter(Project.path.in_({abs_path, str(project_path)}))
        .first()
    )


def _home_vocab(project, task: str | None) -> set[str]:
    """Lowercased vocabulary a memory can match to prove it's relevant to
    this home even without a direct project link — the project's own
    stack/tags plus the task's word tokens (when given)."""
    vocab: set[str] = set()
    if project is not None:
        vocab |= {s.lower() for s in (project.stack or [])}
        vocab |= {t.lower() for t in (project.tags or [])}
    if task:
        import re as _re

        vocab |= {w for w in _re.findall(r"[\w-]+", task.lower()) if len(w) > 2}
    return vocab


def _scoped_canon(
    session: Session,
    *,
    types: list[str],
    include_personal: bool,
    limit: int,
    audience: "_Audience",
) -> list[Memory]:
    """Highest-confidence circulating canon/validated memories of ``types`` in
    the active brain, through the same brain/staging/realm chokepoint every read
    uses, kept to those that apply to ``audience`` (``engine.scope``)."""
    from memee.engine.realm_filter import sharing_filters
    from memee.storage.brains import active_brain
    from memee.storage.staging import active_memories

    q = active_brain(
        active_memories(
            session.query(Memory).filter(
                Memory.type.in_(types),
                Memory.maturity.in_(list(_PERSONA_MATURITIES)),
            )
        )
    )
    for clause in sharing_filters(session, include_personal=include_personal):
        q = q.filter(clause)
    rows = (
        q.order_by(
            Memory.confidence_score.desc(),
            Memory.validation_count.desc(),
        )
        .limit(limit * _HOME_FILTER_OVERFETCH)
        .all()
    )
    # Maturity says how well established a memory is, not where it applies:
    # a validated memory of another project is still that project's.
    rows = [m for m in rows if audience.applies(m)][:limit]
    if rows:
        return rows
    # Young-brain fallback. A freshly set-up or just-imported brain has NOTHING
    # at canon/validated yet (every row is still a hypothesis), which left a
    # persona with an identity and no principles or knowledge at all — the
    # exact moment a new agent most needs priming. Fall back to the best-
    # confidence circulating rows of the same types, still through the same
    # brain/staging/realm chokepoint; the renderer labels them as maturing so
    # the agent knows they are the user's current working knowledge, not proven
    # canon.
    from memee.storage.staging import active_memories as _active

    q2 = active_brain(
        _active(
            session.query(Memory).filter(
                Memory.type.in_(types),
                Memory.maturity != MaturityLevel.DEPRECATED.value,
            )
        )
    )
    for clause in sharing_filters(session, include_personal=include_personal):
        q2 = q2.filter(clause)
    candidates = (
        q2.order_by(
            Memory.confidence_score.desc(),
            Memory.validation_count.desc(),
        )
        .limit(limit * _HOME_FILTER_OVERFETCH)
        .all()
    )
    return [m for m in candidates if audience.applies(m)][:limit]


def _is_maturing(rows: list) -> bool:
    """True when a selection came from the young-brain fallback — nothing in it
    has reached validated/canon yet."""
    return bool(rows) and not any(m.maturity in _PERSONA_MATURITIES for m in rows)


def _routed(
    session: Session,
    task: str,
    *,
    types: list[str],
    include_personal: bool,
    limit: int,
    audience: "_Audience",
    maturities=_PERSONA_MATURITIES,
) -> list[Memory]:
    """The same canon, ordered by relevance to ``task`` instead of confidence.

    Delegates retrieval to ``search.search_memories`` so the persona inherits
    the production ranker (BM25 + vector + tag graph + rerank) *and* its
    brain / staging / realm scoping — a second hand-rolled query here would be
    a second place for a privacy filter to be forgotten. Type and maturity are
    applied to the fused results rather than pushed into the search call
    because the persona wants two types per section and the search API takes
    one; the candidate pool is widened to compensate.
    """
    from memee.engine.search import search_memories

    try:
        results = search_memories(
            session,
            task,
            limit=max(limit * 4, 40),
            include_personal=include_personal,
        )
    except Exception:  # pragma: no cover — routing must never break the export
        return []

    wanted = set(types)
    picked: list[Memory] = []
    for result in results:
        memory = result.get("memory") if isinstance(result, dict) else None
        if memory is None:
            continue
        if (
            memory.type in wanted
            and memory.maturity in maturities
            and audience.applies(memory)
        ):
            picked.append(memory)
        if len(picked) >= limit:
            break
    return picked


def _select(
    session: Session,
    *,
    types: list[str],
    include_personal: bool,
    limit: int,
    routed_limit: int,
    task: str | None,
    audience: "_Audience",
) -> list[Memory]:
    """Relevance-routed when a task is given, confidence-ordered otherwise.

    A task that retrieves nothing falls back to the confidence ordering: an
    empty section teaches a fresh agent less than a slightly off-topic one.
    Either way only memories that apply to ``audience`` are kept: globally,
    cross-project ones; for a project, those plus the project's own.
    """
    if task and task.strip():
        routed = _routed(
            session, task.strip(), types=types,
            include_personal=include_personal, limit=routed_limit,
            audience=audience,
        )
        if routed:
            return routed
    return _scoped_canon(
        session, types=types, include_personal=include_personal, limit=limit,
        audience=audience,
    )


def _select_principles(
    session: Session,
    *,
    include_personal: bool,
    task: str | None,
    audience: "_Audience",
) -> list[Memory]:
    """Decisions + anti-patterns for "How they work": applying to ``audience``,
    at or above the minimum maturity, most established first (then by
    relevance when routed, else by confidence). Uncapped here; the renderer
    applies the item and token caps."""
    from memee.engine.realm_filter import sharing_filters
    from memee.storage.brains import active_brain
    from memee.storage.staging import active_memories

    types = [MemoryType.DECISION.value, MemoryType.ANTI_PATTERN.value]
    floor = _RANK[principles_min_maturity()]
    allowed = [lvl for lvl, r in _RANK.items() if r >= floor]

    if task and task.strip():
        routed = _routed(
            session, task.strip(), types=types,
            include_personal=include_personal,
            limit=max(principles_max_items(), ROUTED_PRINCIPLES),
            audience=audience, maturities=tuple(allowed),
        )
        routed = [m for m in routed if not _folded(m)]
        if routed:
            # Stable sort: maturity first, relevance order within a rung.
            return sorted(routed, key=lambda m: -_RANK.get(m.maturity, 0))

    q = active_brain(
        active_memories(
            session.query(Memory).filter(
                Memory.type.in_(types),
                Memory.maturity.in_(allowed),
                Memory.deprecated_at.is_(None),
            )
        )
    )
    for clause in sharing_filters(session, include_personal=include_personal):
        q = q.filter(clause)
    rows = (
        q.order_by(Memory.confidence_score.desc(), Memory.validation_count.desc())
        .limit(_PRINCIPLE_CANDIDATES)
        .all()
    )
    rows = [m for m in rows if audience.applies(m) and not _folded(m)]
    rows.sort(key=lambda m: -_RANK.get(m.maturity, 0))
    return rows


def _folded(memory: Memory) -> bool:
    """A variant folded under a consolidated rule (``engine.consolidate``):
    the rule speaks for it. Or a decision a newer one replaced."""
    from memee.engine.supersede import out_of_circulation

    return out_of_circulation(memory)


def _principles_header(rows: list[Memory], audience: "_Audience") -> str:
    """A section intro that says exactly what is listed."""
    where = "across their projects"
    if audience.project_path:
        label = audience.home_label
        where += f" or to this project ({label})" if label else " or to this project"
    established = sum(1 for m in rows if m.maturity in _PERSONA_MATURITIES)
    tested = sum(1 for m in rows if m.maturity == MaturityLevel.TESTED.value)
    hypotheses = len(rows) - established - tested
    parts = []
    if established:
        parts.append(f"{established} established (validated or canon)")
    if tested:
        parts.append(f"{tested} tested in practice but not yet established")
    if hypotheses:
        parts.append(f"{hypotheses} untested hypotheses")
    intro = f"Operating principles and things to avoid that apply {where}"
    if established == len(rows):
        return intro + ":"
    return (
        intro + " — " + ", ".join(parts)
        + "; treat the not-yet-established ones as their current working stance:"
    )


def _line(memory: Memory, redact) -> str:
    """One tight bullet: title + a short excerpt, redacted."""
    title = (memory.title or "").strip()
    body = (memory.content or "").strip().replace("\n", " ")
    text = f"{title} — {body}" if body else title
    text = redact(text)
    if len(text) > 240:
        text = text[:237].rstrip() + "…"
    return f"- {text}"


def _now_lines(
    session: Session,
    *,
    include_personal: bool,
    redact,
) -> list[str]:
    """"What they're on now" — open handoffs and the newest episodes.

    Pointers only. A ``ContextBlob`` renders as ``title — age [ctx:abcd1234]``
    exactly as the router's Layer 0.6 renders it, so the handle an agent reads
    here resolves through ``context_read`` / ``memee context show``; bodies are
    withheld because an unresolved handoff must cost one line, not a paragraph.
    Episodes render the same way, minus the handle.
    """
    items: list[str] = []

    try:
        from memee.engine.context_store import age_label, ctx_token, open_contexts

        for blob in open_contexts(session, limit=MAX_NOW_CONTEXTS):
            title = redact((blob.title or "").strip().replace("\n", " "))
            if not title:
                continue
            if len(title) > 90:
                title = title[:87].rstrip() + "…"
            age = age_label(blob.updated_at or blob.created_at)
            items.append(f"- Unfinished: {title} — {age} {ctx_token(blob.id)}")
    except Exception:  # pragma: no cover — the present is never load-bearing
        pass

    try:
        from memee.engine.context_store import age_label
        from memee.engine.episodes import timeline

        remaining = max(0, MAX_NOW_ITEMS - len(items))
        if remaining:
            for episode in timeline(
                session, include_personal=include_personal, limit=remaining
            ):
                title = redact((episode.title or "").strip().replace("\n", " "))
                if not title:
                    continue
                if len(title) > 90:
                    title = title[:87].rstrip() + "…"
                age = age_label(episode.occurred_at or episode.created_at)
                items.append(f"- Recently: {title} — {age}")
    except Exception:  # pragma: no cover
        pass

    if not items:
        return []
    return [
        "## What they're on now",
        "Live context — what's open and what just happened (pointers only; "
        "fetch a `[ctx:…]` body with `memee context show`):",
        *items[:MAX_NOW_ITEMS],
        "",
    ]


def build_persona(
    session: Session,
    *,
    include_personal: bool = False,
    token_budget: int | None = None,
    redact: bool = True,
    task: str | None = None,
    project_path: str | None = None,
    use_llm: bool = False,
) -> str:
    """Render the priming document.

    Identity → voice → present → principles → knowledge, capped at
    ``token_budget``. Knowledge is what gets trimmed first: who someone is, how
    they write and what they are in the middle of survive any budget.

    ``task`` routes the two knowledge sections by relevance (see ``_select``).
    ``project_path`` picks the audience (``engine.scope``): without it the
    persona is global and lists only memories that apply across projects;
    with it, those plus the project's own — never another project's, at any
    maturity. Identity, voice and the
    present are never routed by either; who someone is does not depend on
    where you asked from. ``use_llm`` lets the voice card ask a local model
    to phrase itself better (off by default — the export must not depend on
    an endpoint being up).
    """
    from memee.engine.profile import fact_applies_to, get_profile
    from memee.engine.voice import distill_voice, render_voice
    from memee.redaction import redact_pii, redact_secrets

    budget = token_budget or DEFAULT_PERSONA_TOKEN_BUDGET
    _redact = (lambda t: redact_pii(t, level="internal")) if redact else (lambda t: t)
    # Identity may legitimately hold personal facts (it's you priming your own
    # agent); scrub only secrets there so a name/role survives.
    _redact_identity = redact_secrets if redact else (lambda t: t)

    # Only what holds everywhere, plus the home project's own: a persona is
    # read on every turn by every model.
    profile_facts = [
        f for f in get_profile(session) if fact_applies_to(f, project_path)
    ]
    name = _persona_name(profile_facts)

    lines: list[str] = [
        f"# Working with {name}",
        "",
        f"You are an AI assistant working with {name}. The following is what "
        "Memee — their shared cross-agent memory — knows about who they are, how "
        "they work, and what they've learned. Treat it as durable context: their "
        "preferences, decisions, and hard-won lessons carry across every session.",
        "",
    ]
    if task and task.strip():
        lines.append(
            f"**Focus:** {_redact(task.strip())[:200]} — the principles and "
            "knowledge below are routed to this task."
        )
        lines.append("")

    # ── Who they are ──────────────────────────────────────────────────────
    if profile_facts:
        lines.append("## Who they are")
        for f in profile_facts:
            topic = (f.topic or "").strip()
            content = _redact_identity((f.content or "").strip()).replace("\n", " ")
            if len(content) > 240:
                content = content[:237].rstrip() + "…"
            lines.append(f"- **{topic}:** {content}")
        lines.append("")

    # ── How they write (voice card, omitted without enough signal) ─────────
    try:
        voice = distill_voice(
            session,
            use_llm=use_llm,
            include_personal=include_personal,
            redact=redact,
        )
    except Exception:  # pragma: no cover — a voice card never breaks a persona
        voice = None
    lines.extend(render_voice(voice))

    # ── What they're on now (present tense, pointers only) ────────────────
    lines.extend(
        _now_lines(session, include_personal=include_personal, redact=_redact)
    )

    audience = _Audience(session, project_path, task)

    # ── How they work (decisions + anti-patterns, only where they apply) ──
    candidates = _select_principles(
        session, include_personal=include_personal, task=task,
        audience=audience,
    )
    lines.append("## How they work")
    section_budget = principles_token_budget()
    max_items = principles_max_items()
    chosen: list[Memory] = []
    bullets: list[str] = []
    spent = 0
    for m in candidates:
        if len(chosen) >= max_items:
            break
        bullet = _line(m, _redact)
        cost = _tokens(bullet)
        if spent + cost > section_budget:
            break
        chosen.append(m)
        bullets.append(bullet)
        spent += cost
    if chosen:
        lines.append(_principles_header(chosen, audience))
        lines.extend(bullets)
    else:
        floor = principles_min_maturity()
        state = {
            MaturityLevel.HYPOTHESIS.value: "been recorded",
            MaturityLevel.TESTED.value: "been tested in practice",
        }.get(floor, "been established")
        lines.append(
            "_No operating principles that apply "
            + ("across their projects or to this project" if audience.project_path
               else "across their projects")
            + f" have {state} yet._"
        )
    lines.append("")

    # ── What they know (top canon patterns + lessons) ─────────────────────
    knowledge = _select(
        session,
        types=[MemoryType.PATTERN.value, MemoryType.LESSON.value],
        include_personal=include_personal,
        limit=200,
        routed_limit=ROUTED_KNOWLEDGE,
        task=task,
        audience=audience,
    )
    if knowledge:
        lines.append("## What they know")
        maturing = _is_maturing(knowledge)
        head = ("Their current working knowledge — still maturing, nothing has "
                "reached canon yet " if maturing
                else "Their highest-confidence patterns and lessons ")
        lines.append(
            head
            + ("(most relevant to the focus first):" if task and task.strip()
               else "(most-proven first):")
        )

    footer = (
        "\n---\n_Generated by Memee (memee persona). This is one agent's view of "
        "a shared memory; the full store lives on the user's machine._\n"
    )

    # Assemble identity + voice + present + principles first, then fill
    # knowledge to the budget so the trimming falls on domain knowledge, never
    # on who they are or what they're in the middle of.
    head = "\n".join(lines)
    used = _tokens(head) + _tokens(footer)
    kept_knowledge: list[str] = []
    for m in knowledge:
        bullet = _line(m, _redact)
        cost = _tokens(bullet)
        if used + cost > budget:
            break
        kept_knowledge.append(bullet)
        used += cost

    body = head
    if kept_knowledge:
        body += "\n" + "\n".join(kept_knowledge) + "\n"
    elif knowledge:
        # Budget spent before any knowledge fit — drop the empty header.
        body = body.rstrip()
        if body.endswith("first):"):
            body = body.rsplit("## What they know", 1)[0].rstrip()

    return body.rstrip() + "\n" + footer
