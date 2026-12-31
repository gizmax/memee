"""What did the memory actually do? ``memee proof``.

Counts only use that left evidence (``layer_stats.PROVEN_KINDS``: a citation,
a lookup the agent referred back to, a judged use, an accepted search), never
"was shown". One use is one note in one conversation, however often it was
cited there. No money or hours: nothing here measures them.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

#: Workers act on behalf of a client; alone they do not say which one.
_WORKERS = ("session-learn", "session-llm-judge", "dream", "consolidate", "cli",
            "profile-synth", "capture", "unknown")


def client(agent: str | None) -> str:
    """The app behind an agent label, ``""`` when the label does not tell."""
    a = (agent or "").strip().lower()
    if not a or a in _WORKERS:
        return ""
    if a.startswith("import:"):
        return f"{a.split(':', 1)[1]} history"
    if "claude" in a or a.startswith("local-agent-mode"):
        return "Claude"
    if "codex" in a:
        return "Codex"
    return agent.strip()


def report(session: Session, *, since: datetime, until: datetime | None = None,
           examples: int = 5) -> dict:
    from memee.engine.currency import outdated
    from memee.engine.layer_stats import PROVEN_KINDS, _naive, _usage_rows
    from memee.engine.telemetry import BRIEFING_MARKER
    from memee.storage.audit import ACTION_RECORD
    from memee.storage.models import AuditEvent, Memory, SearchEvent

    since, end = _naive(since), _naive(until) if until else None

    def inside(ts):
        return ts is not None and since <= ts and (end is None or ts < end)

    uses: dict[tuple, dict] = {}
    for kind, mid, ts, sess, agent in _usage_rows(session, since):
        if kind not in PROVEN_KINDS or not inside(ts):
            continue
        # The transcript miner signs for Claude Code; Codex is booked by name.
        who = client(agent) or ("Claude" if agent == "session-learn" else "")
        u = uses.setdefault((mid, sess or f"{ts:%Y-%m-%d}"), {"ts": ts, "by": who})
        u["by"] = u["by"] or who
    ids = {mid for mid, _ in uses}
    notes = {}
    chunk = list(ids)
    for i in range(0, len(chunk), 500):
        for m in session.query(Memory).filter(Memory.id.in_(chunk[i:i + 500])):
            notes[m.id] = m

    shown = {
        sid for sid, ts in session.query(SearchEvent.session_id, SearchEvent.created_at).filter(
            SearchEvent.ranker_version == BRIEFING_MARKER, SearchEvent.returned_count > 0,
            SearchEvent.session_id.isnot(None), SearchEvent.created_at >= since,
        ) if sid and inside(_naive(ts))
    }
    helped = {sess for _, sess in uses}
    crossed: Counter = Counter()
    ages, per_note = [], Counter()
    for (mid, _), u in uses.items():
        m = notes.get(mid)
        if m is None:
            continue
        per_note[mid] += 1
        ages.append(max(0, (u["ts"] - _naive(m.created_at)).days))
        author = client(m.source_agent)
        if author and u["by"] and author != u["by"]:
            crossed[(author, u["by"])] += 1
    recorded = sum(
        inside(_naive(ts)) for (ts,) in session.query(AuditEvent.ts).filter(
            AuditEvent.ts >= since, AuditEvent.action == ACTION_RECORD))
    corrected = sum(
        1 for m in session.query(Memory).filter(Memory.deprecated_at.is_(None)) if outdated(m))
    ages.sort()
    return {
        "since": f"{since:%Y-%m-%d}", "until": f"{end:%Y-%m-%d}" if end else None,
        "uses": len(uses), "notes_used": len(ids), "recorded": recorded,
        "conversations_shown": len(shown), "conversations_helped": len(helped),
        "shown_and_helped": len(shown & helped),
        "median_age_days": ages[len(ages) // 2] if ages else None,
        "crossed": [{"from": a, "to": b, "uses": n} for (a, b), n in crossed.most_common()],
        "corrected": corrected,
        "top": [{"id": mid[:8], "title": notes[mid].title, "uses": n,
                 "type": notes[mid].type} for mid, n in per_note.most_common(examples)],
    }


def render(r: dict, quiet: dict | None = None) -> str:
    span = f"{r['since']} – {r['until'] or 'today'}"
    out = [f"# What Memee did, {span}", ""]
    if not r["uses"]:
        out.append("No note was provably used in this period.")
    else:
        out += [
            f"- **{r['notes_used']} notes used**, {r['uses']} times, in "
            f"{r['conversations_helped']} conversations.",
            f"- Notes were shown in {r['conversations_shown']} conversations; "
            f"{r['shown_and_helped']} of those provably used one.",
            f"- Half of the notes were older than {r['median_age_days']} days when used.",
        ]
        out += [f"- {c['from']} → {c['to']}: {c['uses']}× one app used what the other had written."
                for c in r["crossed"]]
    out.append(f"- Notes recorded: {r['recorded']}.")
    if r["corrected"]:
        out.append(f"- {r['corrected']} notes now carry a correction from a newer one.")
    if r["top"]:
        out += ["", "## Most used", ""]
        out += [f"- {t['uses']}× {t['title']} (mem:{t['id']})" for t in r["top"]]
    if quiet:
        out += ["", "## With and without notes on every prompt", ""]
        for name, g in quiet.items():
            n, p = g["conversations"] or 1, g["prompts"] or 1
            label = "every prompt" if name == "lines" else "opening only"
            out.append(f"- {label}: {g['conversations']} conversations, "
                       f"{g['used'] / n:.2f} notes used per conversation, "
                       f"{100 * g['corrections'] / p:.1f} corrections per 100 prompts")
        if min(g["conversations"] for g in quiet.values()) < 30:
            out.append("- Fewer than 30 conversations in a group: too early to tell.")
    return "\n".join(out) + "\n"


def monthly(session: Session, now: datetime | None = None):
    """Write last month's report once (``briefs/proof-YYYYMM.md``); its path,
    or ``None`` when it is already there or the month holds nothing."""
    from memee.bar.briefs import briefs_dir
    from memee.storage.models import utcnow

    now = now or utcnow()
    first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    start = (first - timedelta(days=1)).replace(day=1)
    path = briefs_dir() / f"proof-{start:%Y%m}.md"
    if path.exists():
        return None
    r = report(session, since=start, until=first)
    if not (r["uses"] or r["recorded"] or r["conversations_shown"]):
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(r), encoding="utf-8")
    return path
