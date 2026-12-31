"""Canon drafting — propose rules from your own recurring themes.

``memee insight`` already tells you *that* something recurs: "``contoso`` came
up 89× this week". What it could never say is what the rule IS. Ninety notes
carrying one tag are tacit knowledge — the practice is in there, repeated,
obvious to the person who lived it, and written down nowhere as a rule an
agent could follow.

This module closes that gap. For a recurring theme it gathers the circulating
memories under that tag, hands the local model a compact digest, and asks for a
handful of candidate canon rules: what to do (or never do), WHY it holds, WHEN
it applies. Nothing it produces goes live. Every accepted draft lands in the
**staging pen** (``status='staged'``), invisible to search, briefing,
propagation and dream until a human runs ``memee stage commit``.

Three design commitments, in order of importance:

* **Never auto-live.** A rule Memee wrote about you is a hypothesis about you.
  It sits in the pen with the same gate, classification, realm policy and audit
  trail as anything else a human records — and one more constraint the human
  path does not have: it cannot be written active. There is no flag for it.

* **No model, no drafts.** Every failure mode — kill switch, endpoint down,
  timeout, unparseable reply, empty array — returns ``[]``. There is
  deliberately no heuristic fallback: a template-generated "rule" that nobody
  actually follows is worse than no rule, because it looks like knowledge and
  will be committed by a tired operator.

* **Only what the digest supports.** The prompt forbids invention and the
  digest is secret-redacted before it leaves the process. The model condenses;
  it does not research.

Domain-agnostic throughout: the prompt names no profession, and the tags,
vocabulary and examples all come from the user's own notes, so a lawyer's
theme drafts a rule about matters and a chef's drafts one about suppliers.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from memee.storage.models import MaturityLevel, Memory, MemoryTag

logger = logging.getLogger(__name__)

#: Every draft carries this tag, so a whole proposal run is greppable
#: (``memee search canon-draft --include-staged``) and revocable.
DRAFT_TAG = "canon-draft"

# How many memories under a theme the model is shown. Enough to see a repeat,
# short enough for a local model's context and one interactive wait.
_MAX_DIGEST_MEMORIES = 24
_EXCERPT_CHARS = 400
_MAX_DIGEST_CHARS = 12_000

# Drafting reads several notes and writes several rules — a heavier ask than
# insight's one-paragraph synthesis, so a longer leash. Still bounded: this
# runs in a terminal a human is watching.
_DRAFT_TIMEOUT = 90.0

_TYPES = ("pattern", "decision", "lesson", "anti_pattern")

# Gate-shaped bounds. The quality gate wants title ≥10 / content ≥15; we ask
# the model for more than that and drop anything under, so a malformed item
# fails here rather than as a gate rejection we have to explain.
_MIN_TITLE = 10
_MAX_TITLE = 200
_MIN_CONTENT = 40
_MAX_CONTENT = 4000
_MAX_TAGS = 6


def enabled() -> bool:
    """``MEMEE_CANON_DRAFT=0`` (or false/no/off) is the kill switch.

    ``MEMEE_INSIGHT_LLM=0`` also disables drafting: it is the operator saying
    "do not call the model from the brief", and drafting is exactly that call.
    """
    raw = (os.environ.get("MEMEE_CANON_DRAFT") or "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    from memee.engine.insight import llm_enabled

    return llm_enabled()


# ── Gathering the theme's memories ────────────────────────────────────────


def _scoped(session: Session, query, *, include_personal: bool = False):
    """Brain + staging + realm + maturity chokepoint — every read uses it.

    Personal-realm rows are excluded by default and confidential ones are
    capped out by ``sharing_filters``' ceiling: a draft is a candidate for
    *shared* canon, and the digest leaves this process for a model. Neither
    is a place for the personal layer.

    Deprecated rows are excluded too. A lesson is retired precisely because it
    turned out to be wrong; feeding it to the model as evidence for a rule
    would launder a retracted claim back into the staging pen. Same exclusion
    ``interview._has_decision_or_canon`` and
    ``quality_gate._contradiction_candidates`` make.
    """
    from memee.engine.realm_filter import sharing_filters
    from memee.storage.brains import active_brain
    from memee.storage.staging import active_memories

    q = active_brain(active_memories(query)).filter(
        Memory.maturity != MaturityLevel.DEPRECATED.value
    )
    for clause in sharing_filters(session, include_personal=include_personal):
        q = q.filter(clause)
    return q


def theme_memories(
    session: Session,
    tag: str,
    *,
    days: int = 7,
    limit: int = _MAX_DIGEST_MEMORIES,
    include_personal: bool = False,
) -> list[Memory]:
    """Circulating memories carrying ``tag`` in the active brain, recent first.

    The window is a *preference*, not a filter: a theme that spiked this week
    is usually the visible part of something the user has been recording for
    months, and a rule drafted from seven days of notes would miss it. Rows
    inside the window come first; older ones under the same tag fill the
    remaining slots.
    """
    tag = (tag or "").strip().lower()
    if not tag:
        return []

    base = session.query(Memory).join(MemoryTag, MemoryTag.memory_id == Memory.id)
    rows = (
        _scoped(session, base.filter(MemoryTag.tag == tag),
                include_personal=include_personal)
        .order_by(Memory.created_at.desc())
        .limit(max(1, limit) * 3)
        .all()
    )

    if not rows:
        # The MemoryTag index is populated by ``sync_memory_tags`` at every
        # write path, but a row inserted straight through the ORM (a fixture, a
        # hand-repaired DB, a pack installed before 2.4.14) has JSON tags and no
        # index entry. Fall back to a bounded scan over the same scoped set
        # rather than reporting a theme as empty.
        candidates = (
            _scoped(session, session.query(Memory),
                    include_personal=include_personal)
            .order_by(Memory.created_at.desc())
            .limit(500)
            .all()
        )
        rows = [
            m for m in candidates
            if tag in {(t or "").strip().lower() for t in (m.tags or [])}
        ]

    if not rows:
        return []

    cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, int(days or 1)))

    def _recent(m: Memory) -> bool:
        created = m.created_at
        if created is None:
            return False
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return created >= cutoff

    ordered = [m for m in rows if _recent(m)] + [m for m in rows if not _recent(m)]
    return ordered[: max(1, limit)]


def build_digest(memories: list[Memory], tag: str) -> str:
    """The theme's notes as compact, secret-redacted text for the model."""
    from memee.redaction import redact_secrets

    lines = [f'Theme tag: "{tag}"', f"Notes carrying it: {len(memories)}", ""]
    for i, m in enumerate(memories, start=1):
        title = (m.title or "").strip()
        body = " ".join((m.content or "").split())
        if len(body) > _EXCERPT_CHARS:
            body = body[:_EXCERPT_CHARS].rstrip() + "…"
        others = [
            t for t in (m.tags or [])
            if (t or "").strip().lower() not in (tag, DRAFT_TAG)
        ]
        head = f"{i}. [{m.type}] {title}" if title else f"{i}. [{m.type}] (untitled)"
        if others:
            head += f"  (tags: {', '.join(others[:6])})"
        lines.append(head)
        if body:
            lines.append(f"   {body}")
    digest = "\n".join(lines)
    if len(digest) > _MAX_DIGEST_CHARS:
        digest = digest[:_MAX_DIGEST_CHARS] + "\n…[truncated]"
    return redact_secrets(digest)


# ── Prompt ────────────────────────────────────────────────────────────────

_DRAFT_SYSTEM = (
    "You turn a person's recurring, tacit working knowledge into explicit "
    "candidate RULES for their personal work-memory system. They may be in ANY "
    "profession — a lawyer, doctor, accountant, teacher, chef, engineer, "
    "marketer, researcher — so never assume a domain and never use vocabulary "
    "the notes themselves do not contain.\n\n"
    "You are given several notes the person recorded that all carry the same "
    "theme tag. Somewhere in the repetition is a practice they follow without "
    "ever having written it down. Your job is to state it.\n\n"
    "Hard constraints:\n"
    "- State ONLY what these notes support. Never invent a fact, tool, name, "
    "number, person or consequence that is not in them. If you are unsure a "
    "rule is really there, leave it out.\n"
    "- One rule per genuinely repeated practice. Return FEWER than the maximum "
    "when the notes support fewer, and an EMPTY array when they support none. "
    "An empty array is a correct, expected answer.\n"
    "- Each rule must stand alone: someone reading it in six months, without "
    "these notes, must be able to act on it.\n"
    '- "type" is one of: "pattern" (do this), "anti_pattern" (never do this), '
    '"decision" (X was chosen over Y), "lesson" (what went wrong and what it '
    "taught).\n"
    '- "title": 10-120 characters, stating the rule itself, not naming a '
    'topic. Good: "Confirm the filing deadline in writing before booking '
    'work". Bad: "Filing deadlines".\n'
    '- "content": 2-5 sentences that include WHY the rule holds and WHEN it '
    "applies.\n"
    '- "tags": 2-5 short lowercase tags taken from the notes\' own vocabulary.\n'
    "- Write in the language the notes are written in.\n\n"
    "Respond ONLY with a single JSON object, no prose, no markdown fences:\n"
    '{"rules": [{"type": "pattern", "title": "...", "content": "...", '
    '"tags": ["..."]}]}'
)


def build_draft_messages(tag: str, digest: str, max_rules: int) -> list[dict]:
    """The chat messages for one drafting call."""
    return [
        {"role": "system", "content": _DRAFT_SYSTEM},
        {"role": "user", "content": (
            f"Here are my notes that all carry the theme tag \"{tag}\". Propose "
            f"at most {max_rules} candidate rules that make the recurring, "
            "unwritten practice in them explicit. Only what the notes "
            f"support.\n\n{digest}"
        )},
    ]


# ── Response parsing ──────────────────────────────────────────────────────


def _rule_list(reply: str) -> list:
    """The model's rules array, however it chose to wrap it.

    ``extract_json`` finds the last balanced ``{...}``; a model that answered
    with a bare top-level array slips past it, so that shape is scanned for
    separately. Anything else yields ``[]``.
    """
    from memee.engine.llm_extract import extract_json

    obj = extract_json(reply or "")
    if isinstance(obj, dict):
        for key in ("rules", "canon", "drafts", "candidates", "items"):
            value = obj.get(key)
            if isinstance(value, list):
                return value
        # A single rule returned unwrapped.
        if obj.get("title") and obj.get("content"):
            return [obj]

    text = (reply or "").strip()
    depth = 0
    start = -1
    in_str = False
    escape = False
    spans: list[str] = []
    for i, ch in enumerate(text):
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "[":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "]":
            if depth > 0:
                depth -= 1
                if depth == 0 and start >= 0:
                    spans.append(text[start : i + 1])
                    start = -1
    for span in reversed(spans):
        try:
            parsed = json.loads(span)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, list):
            return parsed
    return []


def _coerce_rule(raw, tag: str) -> dict | None:
    """One model item → a clean draft dict, or ``None`` if unusable.

    Malformed items are dropped silently rather than repaired: a rule whose
    body the model forgot is not a rule, and guessing one back would be the
    fabrication the whole module refuses to do.
    """
    if not isinstance(raw, dict):
        return None

    title = raw.get("title")
    content = raw.get("content")
    if not isinstance(title, str) or not isinstance(content, str):
        return None
    title = " ".join(title.split()).strip().strip("#*` ")
    content = content.strip()
    if len(title) < _MIN_TITLE or len(content) < _MIN_CONTENT:
        return None
    title = title[:_MAX_TITLE]
    content = content[:_MAX_CONTENT]
    if content.strip().lower() == title.strip().lower():
        return None

    mem_type = raw.get("type")
    mem_type = mem_type.strip().lower().replace("-", "_") if isinstance(mem_type, str) else ""
    if mem_type not in _TYPES:
        mem_type = "pattern"

    tags: list[str] = []
    raw_tags = raw.get("tags")
    if isinstance(raw_tags, str):
        raw_tags = [raw_tags]
    if isinstance(raw_tags, list):
        for t in raw_tags:
            if not isinstance(t, str):
                continue
            clean = " ".join(t.split()).strip().lower()[:100]
            if clean and clean not in tags:
                tags.append(clean)
    tags = tags[:_MAX_TAGS]
    # The theme and the draft marker are ours, not the model's: they make the
    # draft findable under its theme and revocable as a batch.
    for own in (tag.strip().lower(), DRAFT_TAG):
        if own and own not in tags:
            tags.append(own)

    return {"type": mem_type, "title": title, "content": content, "tags": tags}


# ── Drafting ──────────────────────────────────────────────────────────────


def draft_canon_for_theme(
    session: Session,
    tag: str,
    *,
    days: int = 7,
    max_rules: int = 5,
    use_llm: bool = True,
    include_personal: bool = False,
    base_url: str | None = None,
    model: str | None = None,
    timeout: float | None = None,
) -> list[dict]:
    """Candidate canon rules for one recurring theme, or ``[]``.

    Returns a list of ``{"type", "title", "content", "tags", "from_memories"}``
    dicts — nothing is written here. ``[]`` on every failure mode: kill switch
    set, ``use_llm=False``, no memories under the tag, endpoint down, timeout,
    unparseable reply, or a reply whose items are all malformed. This function
    never raises, and it never fabricates: without a model there are no drafts.
    """
    if not use_llm or not enabled():
        return []
    max_rules = max(1, int(max_rules or 1))

    memories = theme_memories(
        session, tag, days=days, include_personal=include_personal
    )
    if not memories:
        return []

    digest = build_digest(memories, tag)

    from memee.engine.llm_extract import chat_completion

    try:
        reply = chat_completion(
            build_draft_messages(tag, digest, max_rules),
            base_url=base_url,
            model=model,
            timeout=_DRAFT_TIMEOUT if timeout is None else timeout,
            retries=0,
        )
    except Exception as exc:
        logger.debug("canon drafting unavailable for %r: %s", tag, exc)
        return []

    if not isinstance(reply, str):
        return []

    source_ids = [m.id for m in memories]
    drafts: list[dict] = []
    seen: set[str] = set()
    for raw in _rule_list(reply)[: max_rules * 3]:
        rule = _coerce_rule(raw, tag)
        if rule is None:
            continue
        key = rule["title"].strip().lower()
        if key in seen:
            continue
        seen.add(key)
        rule["from_memories"] = source_ids
        drafts.append(rule)
        if len(drafts) >= max_rules:
            break
    return drafts


# ── Writing drafts into the staging pen ───────────────────────────────────


def _evidence(tag: str, source_ids: list[str]) -> list[dict]:
    return [{
        "kind": "canon_draft",
        "theme": tag,
        "from_memories": list(source_ids)[:_MAX_DIGEST_MEMORIES],
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }]


def stage_draft(
    session: Session,
    draft: dict,
    tag: str,
    *,
    agent: str = "canon-draft",
    commit: bool = False,
) -> dict:
    """Write one draft into the staging pen. Returns a status dict.

    The same gate every recorded memory goes through, in the same order the
    CLI's ``record --stage`` runs it — hard blocklist, quality gate,
    classification, edition/realm policy, tag index, audit — with one
    difference that is the point of the module: ``status`` is *always*
    ``staged``. There is no parameter that makes it active.

    ``status`` is one of ``staged`` / ``blocked`` / ``duplicate`` /
    ``rejected`` / ``refused``.
    """
    from memee.engine.quality_gate import run_quality_gate
    from memee.engine.tag_index import sync_memory_tags
    from memee.provenance import stamp
    from memee.storage.audit import ACTION_RECORD, log_event
    from memee.storage.realms import is_hard_blocked
    from memee.storage.staging import STATUS_STAGED

    title = draft.get("title") or ""
    content = draft.get("content") or ""
    tags = list(draft.get("tags") or [])
    mem_type = draft.get("type") or "pattern"

    if is_hard_blocked(f"{title}\n{content}"):
        return {"status": "blocked", "title": title,
                "issues": ["hard-blocklisted content"]}

    gate = run_quality_gate(
        session, title, content, tags, mem_type, source="llm",
    )
    if gate.merged or gate.merged_id:
        # A draft that merely restates something already stored is not new
        # knowledge. It is NOT merged into the existing memory either: a model
        # paraphrase must not rewrite a body a human wrote.
        return {"status": "duplicate", "title": title,
                "merged_id": gate.merged_id,
                "similarity": gate.dedup_similarity}
    if not gate.accepted:
        return {"status": "rejected", "title": title, "issues": list(gate.issues)}

    memory = Memory(
        type=mem_type,
        title=title,
        content=content,
        tags=tags,
        confidence_score=gate.initial_confidence,
        source_type=gate.source_type,
        quality_score=gate.quality_score,
        # Never negotiable: a proposed rule is a hypothesis about the user and
        # enters circulation only when a human commits it.
        status=STATUS_STAGED,
        evidence_chain=_evidence(tag, draft.get("from_memories") or []),
    )
    stamp(memory, agent=agent, default_agent=agent)

    from memee import plugins

    plugins.classify_memory(memory)
    allowed, reason = plugins.check_write_allowed(memory, session)
    if not allowed:
        return {"status": "refused", "title": title,
                "issues": [reason or "realm not allowed by policy"]}

    session.add(memory)
    session.flush()
    sync_memory_tags(session, memory)
    log_event(session, ACTION_RECORD, memory, actor_agent=agent)
    if commit:
        session.commit()
    return {
        "status": "staged",
        "id": memory.id,
        "title": memory.title,
        "type": memory.type,
        "theme": tag,
    }


def _themes(session: Session, *, days: int, tags: list[str] | None) -> list[str]:
    """The theme tags to draft for: the caller's, else the recurring ones."""
    if tags:
        out: list[str] = []
        for t in tags:
            clean = (t or "").strip().lower()
            if clean and clean not in out:
                out.append(clean)
        return out

    from memee.engine.insight import generate_insight

    data = generate_insight(session, days=days)
    out = []
    for item in data.get("themes") or []:
        slug = (item.get("slug") or "").strip().lower()
        if slug and slug not in out:
            out.append(slug)
    return out


def propose_canon(
    session: Session,
    *,
    days: int = 7,
    tags: list[str] | None = None,
    max_rules: int = 5,
    use_llm: bool = True,
    commit: bool = True,
    include_personal: bool = False,
    base_url: str | None = None,
    model: str | None = None,
    timeout: float | None = None,
) -> dict:
    """Draft candidate canon for every recurring theme and stage it.

    With ``commit=False`` nothing is written at all — the drafts come back for
    inspection and the session is untouched. Otherwise each accepted draft is
    written to the staging pen and one audit event is logged per write.

    Returns ``{"disabled", "dry_run", "period_days", "themes", "staged",
    "counts"}``; ``counts`` totals drafted / staged / duplicate / rejected /
    blocked / refused across every theme.
    """
    counts = {"drafted": 0, "staged": 0, "duplicate": 0,
              "rejected": 0, "blocked": 0, "refused": 0}
    result: dict = {
        "disabled": not enabled(),
        "llm": bool(use_llm),
        "dry_run": not commit,
        "period_days": days,
        "themes": [],
        "staged": [],
        "counts": counts,
    }
    if result["disabled"] or not use_llm:
        return result

    for tag in _themes(session, days=days, tags=tags):
        drafts = draft_canon_for_theme(
            session, tag, days=days, max_rules=max_rules, use_llm=use_llm,
            include_personal=include_personal,
            base_url=base_url, model=model, timeout=timeout,
        )
        entry = {"tag": tag, "drafts": drafts, "staged": [],
                 "duplicate": 0, "rejected": 0, "blocked": 0, "refused": 0}
        counts["drafted"] += len(drafts)

        if commit:
            for draft in drafts:
                try:
                    # One transaction per draft: a draft that trips a DB
                    # constraint must not roll back the ones already staged.
                    outcome = stage_draft(session, draft, tag, commit=True)
                except Exception as exc:  # noqa: BLE001 — one bad draft must
                    # not lose the rest of the run.
                    logger.warning("canon draft failed for %r: %s", tag, exc)
                    session.rollback()
                    continue
                status = outcome.get("status")
                if status == "staged":
                    entry["staged"].append(outcome)
                    result["staged"].append(outcome)
                    counts["staged"] += 1
                elif status in entry:
                    entry[status] += 1
                    counts[status] += 1

        result["themes"].append(entry)
    return result


# ── Rendering ─────────────────────────────────────────────────────────────


def format_proposal(data: dict) -> str:
    """The receipt: what was drafted, what was staged, what to do next."""
    if data.get("disabled"):
        return (
            "Canon drafting is off (MEMEE_CANON_DRAFT=0 or MEMEE_INSIGHT_LLM=0).\n"
        )
    if not data.get("llm", True):
        return (
            "Nothing drafted: proposing canon needs the local model and there "
            "is no heuristic fallback — a fabricated rule is worse than none.\n"
        )

    counts = data.get("counts") or {}
    lines = ["# Canon proposed from your recurring themes", ""]
    themes = data.get("themes") or []
    if not themes:
        lines.append(
            "No recurring themes in the window — nothing to draft from. "
            "Widen it with `--days 30`, or name a tag with `--tag <tag>`."
        )
        return "\n".join(lines) + "\n"

    dry = data.get("dry_run")
    for entry in themes:
        drafts = entry.get("drafts") or []
        if not drafts:
            lines.append(
                f"## “{entry['tag']}” — no rule the notes clearly support"
            )
            lines.append("")
            continue
        staged = entry.get("staged") or []
        head = f"## “{entry['tag']}” — {len(drafts)} draft(s)"
        if not dry:
            head += f", {len(staged)} staged"
        lines.append(head)
        for draft in drafts:
            lines.append(f"- **[{draft['type']}] {draft['title']}**")
            body = " ".join((draft.get("content") or "").split())
            if body:
                lines.append(f"  {body[:300]}")
            lines.append(f"  tags: {', '.join(draft.get('tags') or [])}")
        skipped = [
            f"{entry[k]} {k}" for k in ("duplicate", "rejected", "blocked", "refused")
            if entry.get(k)
        ]
        if skipped:
            lines.append(f"  (skipped: {', '.join(skipped)})")
        lines.append("")

    if dry:
        lines.append(
            f"Dry run — nothing written. {counts.get('drafted', 0)} draft(s) "
            "would go to the staging pen; re-run without `--dry-run` to stage "
            "them."
        )
        return "\n".join(lines).rstrip() + "\n"

    staged_ids = [s["id"][:8] for s in (data.get("staged") or [])]
    lines.append(
        f"{counts.get('staged', 0)} draft(s) staged — none of this is live yet."
    )
    if staged_ids:
        lines.append(
            "Review with `memee stage list`, then "
            f"`memee stage commit {staged_ids[0]}` (or `--all`); "
            "`memee stage drop <hash>` throws one away."
        )
    return "\n".join(lines).rstrip() + "\n"
