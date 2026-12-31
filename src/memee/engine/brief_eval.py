"""Relevance evaluation of the per-prompt briefing (``memee eval brief``).

Replays real historical hook prompts through the per-prompt routing path
(:func:`engine.hook_brief.route_hook_prompt`) and asks a local LLM whether
each memory the briefing would show is relevant to the prompt. Reports
precision and volume, so a routing change can be measured instead of
guessed at.

Pipeline:

* **Sample** -- briefing events (``ranker_version='briefing'``) written by a
  hook actor (``actor_agent LIKE '%hook%'``); ``query_text`` is the cleaned
  prompt. Identical prompts are deduped, empty ones dropped, and the sample
  is deterministic for a given ``seed``.
* **Home project** -- ``search_events`` has no project column. The hook was
  run with ``--project "$CLAUDE_PROJECT_DIR"``, so the event's
  ``session_id`` is resolved to (1) the ``cwd`` its Claude Code transcript
  (``<root>/<slug>/<session_id>.jsonl``) declares, else (2)
  ``agent_sessions.project`` (written by the SessionEnd miner). A prompt
  neither resolves is replayed with no home project and labelled
  ``project_source='none'``.
* **Replay** -- read-only: telemetry off, one outer transaction that is
  rolled back (:func:`read_only_session`).
* **Judge** -- one strict-JSON verdict per (prompt, memory) pair through the
  session-LLM endpoint plumbing (``session_llm.endpoint_alive`` /
  ``call_llm``: own model and key per endpoint, loopback key never sent to
  a remote host). Verdicts are cached on disk; a malformed reply counts as
  *unjudged*, never as irrelevant.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Callable, Iterable

logger = logging.getLogger("memee.brief_eval")

#: Layers whose bullets depend on the prompt -- the ones worth judging.
#: Always-on layers (critical APs, pinned, handoff pointers, staging line)
#: are counted but not judged: they are not routing.
ALWAYS_ON = frozenset({"L0", "L0.5", "L0.6", "L0.65"})

PROMPT_CHARS = 1500       # prompt text shown to the judge
MEMORY_CHARS = 400        # memory body shown to the judge
WORST_N = 15


def default_cache_path() -> Path:
    home = Path(os.environ.get("MEMEE_HOME") or (Path.home() / ".memee"))
    return home / "eval" / "brief_judge.jsonl"


def parse_since(value: str | None) -> timedelta | None:
    """``"30d"`` / ``"12h"`` / ``"2w"`` / ``"30"`` (days) → timedelta; empty → None."""
    if not value:
        return None
    m = re.fullmatch(r"\s*(\d+)\s*([dhw]?)\s*", str(value).lower())
    if not m:
        raise ValueError(f"cannot parse --since {value!r} (use e.g. 30d, 12h, 2w)")
    n, unit = int(m.group(1)), m.group(2) or "d"
    return {"d": timedelta(days=n), "h": timedelta(hours=n), "w": timedelta(weeks=n)}[unit]


# ── Sampling + project recovery ───────────────────────────────────────


@dataclass
class PromptSample:
    prompt: str
    event_ids: list[str] = field(default_factory=list)
    session_ids: list[str] = field(default_factory=list)
    actors: list[str] = field(default_factory=list)
    first_seen: str = ""
    project_path: str | None = None
    project_source: str = "none"     # transcript | agent_session | none


def transcript_index(root: Path | str | None) -> dict[str, Path]:
    """``session_id → transcript path`` for top-level transcripts under ``root``."""
    from memee.engine.transcript import discover_transcripts

    try:
        return {p.stem: p for p in discover_transcripts(Path(root) if root else None)}
    except Exception:
        return {}


class ProjectResolver:
    """session id → home project path, with the source it came from."""

    def __init__(self, session, transcripts: dict[str, Path] | None = None):
        self.session = session
        self.transcripts = transcripts or {}
        self._cache: dict[str, tuple[str | None, str]] = {}

    def resolve(self, session_id: str | None) -> tuple[str | None, str]:
        sid = (session_id or "").strip()
        if not sid:
            return None, "none"
        if sid in self._cache:
            return self._cache[sid]
        out: tuple[str | None, str] = (None, "none")
        path = self.transcripts.get(sid)
        if path is not None:
            from memee.engine.transcript import transcript_cwd

            cwd = transcript_cwd(path)
            if cwd:
                out = (cwd, "transcript")
        if out[0] is None:
            from memee.storage.models import AgentSession

            row = self.session.get(AgentSession, sid)
            if row is not None and (row.project or "").strip():
                out = (row.project.strip(), "agent_session")
        self._cache[sid] = out
        return out


def sample_prompts(
    session,
    *,
    sample: int,
    seed: int = 42,
    since: timedelta | None = None,
    transcripts: dict[str, Path] | None = None,
    actor_like: str = "%hook%",
) -> tuple[list[PromptSample], dict]:
    """Deterministic sample of distinct hook prompts, home project resolved.

    Returns ``(samples, stats)``; ``stats`` counts events, distinct prompts
    and the project-source coverage of the whole population (not just the
    sample), so the report can say how much of history is resolvable.
    """
    from memee.engine.telemetry import BRIEFING_MARKER
    from memee.storage.models import SearchEvent, utcnow

    q = session.query(
        SearchEvent.id, SearchEvent.query_text, SearchEvent.session_id,
        SearchEvent.actor_agent, SearchEvent.created_at,
    ).filter(
        SearchEvent.ranker_version == BRIEFING_MARKER,
        SearchEvent.actor_agent.like(actor_like),
    )
    if since is not None:
        q = q.filter(SearchEvent.created_at >= utcnow() - since)
    rows = q.order_by(SearchEvent.created_at, SearchEvent.id).all()

    groups: dict[str, PromptSample] = {}
    events = 0
    for ev_id, text, sid, actor, created in rows:
        prompt = (text or "").strip()
        if not prompt:
            continue
        events += 1
        g = groups.get(prompt)
        if g is None:
            g = groups[prompt] = PromptSample(prompt=prompt, first_seen=str(created or ""))
        g.event_ids.append(ev_id)
        if sid and sid not in g.session_ids:
            g.session_ids.append(sid)
        if actor and actor not in g.actors:
            g.actors.append(actor)

    resolver = ProjectResolver(session, transcripts)

    def _resolve(g: PromptSample) -> None:
        for sid in g.session_ids:
            path, src = resolver.resolve(sid)
            if path:
                g.project_path, g.project_source = path, src
                return

    population = sorted(groups.values(), key=lambda g: g.prompt)
    coverage = Counter()
    for g in population:
        _resolve(g)
        coverage[g.project_source] += 1

    rng = random.Random(seed)
    if sample and sample < len(population):
        picked = rng.sample(population, sample)
    else:
        picked = list(population)
        rng.shuffle(picked)
    stats = {
        "events": events,
        "distinct_prompts": len(population),
        "population_project_source": dict(coverage),
        "sample_project_source": dict(Counter(g.project_source for g in picked)),
    }
    return picked, stats


# ── Read-only replay ───────────────────────────────────────────────────


@contextmanager
def read_only_session(engine):
    """A session whose every write is rolled back, with telemetry off.

    Belt and braces: ``MEMEE_TELEMETRY=0`` stops the briefing/search event
    recorders (they open their own session on the same bind), and the whole
    replay runs inside one outer transaction on a single connection that is
    rolled back at the end, so anything else that writes vanishes too.
    """
    from sqlalchemy.orm import Session

    prev = os.environ.get("MEMEE_TELEMETRY")
    os.environ["MEMEE_TELEMETRY"] = "0"
    conn = engine.connect()
    trans = conn.begin()
    session = Session(bind=conn, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        try:
            session.close()
        finally:
            try:
                trans.rollback()
            finally:
                conn.close()
                if prev is None:
                    os.environ.pop("MEMEE_TELEMETRY", None)
                else:
                    os.environ["MEMEE_TELEMETRY"] = prev


@dataclass
class Bullet:
    layer: str
    ref: str
    memory_id: str | None
    title: str = ""
    mtype: str = ""
    body_hash: str = ""
    snippet: str = ""
    scope: str = "no-home"           # own | foreign | no-home
    judged_layer: bool = True


@dataclass
class Replay:
    sample: PromptSample
    task: str
    silent: bool
    bullets: list[Bullet]
    compact: str = ""

    @property
    def routed(self) -> list[Bullet]:
        return [b for b in self.bullets if b.judged_layer]


def body_hash(memory) -> str:
    h = hashlib.sha256()
    h.update((memory.title or "").encode("utf-8"))
    h.update(b"\0")
    h.update((memory.content or "").encode("utf-8"))
    return h.hexdigest()


def _scope_fn(session, project_path: str | None):
    """memory → own/foreign/no-home, using the router's own foreign test."""
    if not project_path:
        return lambda m: "no-home"
    from memee.engine import router

    try:
        abs_path = str(Path(project_path).resolve(strict=False))
    except OSError:
        abs_path = project_path
    home = router._find_project(session, abs_path)
    stack = {t.lower() for t in router._get_stack_tags(home)}
    others = router._other_project_names(session, home, abs_path)
    home_id = home.id if home is not None else None

    def scope(m) -> str:
        try:
            return "foreign" if router._is_foreign_memory(m, home_id, others, stack) else "own"
        except Exception:
            return "own"

    return scope


def replay_one(session, s: PromptSample, *, fast: bool, budget: int) -> Replay:
    from memee.engine.hook_brief import route_hook_prompt
    from memee.engine.telemetry import _resolve_short_hashes
    from memee.storage.models import Memory

    hb = route_hook_prompt(session, s.project_path, s.prompt, budget=budget, fast=fast)
    if hb.silent:
        return Replay(sample=s, task="", silent=True, bullets=[])
    scope = _scope_fn(session, s.project_path)
    bullets: list[Bullet] = []
    for b in hb.bullets:
        if b["kind"] != "mem":
            continue
        ids = _resolve_short_hashes(session, [b["ref"]])
        mid = ids[0] if ids else None
        m = session.get(Memory, mid) if mid else None
        bullets.append(Bullet(
            layer=b["layer"], ref=b["ref"], memory_id=mid,
            title=(m.title if m else "") or "",
            mtype=(m.type if m else "") or "",
            body_hash=body_hash(m) if m else "",
            snippet=((m.content or "")[:MEMORY_CHARS] if m else ""),
            scope=scope(m) if m else "no-home",
            judged_layer=b["layer"] not in ALWAYS_ON,
        ))
    return Replay(sample=s, task=hb.task, silent=False, bullets=bullets, compact=hb.compact)


def replay_all(engine, samples: Iterable[PromptSample], *, mode: str = "fast",
               budget: int = 200, on_progress: Callable | None = None) -> list[Replay]:
    """Replay every sample read-only. ``mode`` is ``fast`` (lexical, what the
    hook runs) or ``semantic`` (vectors on)."""
    if mode not in ("fast", "semantic"):
        raise ValueError(f"unknown mode {mode!r}")
    out: list[Replay] = []
    with read_only_session(engine) as session:
        for i, s in enumerate(samples):
            try:
                out.append(replay_one(session, s, fast=(mode == "fast"), budget=budget))
            except Exception as exc:  # one bad prompt must not sink the run
                logger.warning("replay failed for %r: %s", s.prompt[:60], exc)
                session.rollback()
                out.append(Replay(sample=s, task="", silent=False, bullets=[],
                                  compact=f"<replay error: {exc}>"))
            if on_progress:
                on_progress(i + 1)
    return out


# ── Judge ──────────────────────────────────────────────────────────────


JUDGE_SYSTEM = (
    "You evaluate a memory system that injects stored notes into an AI "
    "agent's context when the user sends a prompt. Decide whether ONE note is "
    "relevant to ONE prompt.\n"
    "Relevant means: a competent agent starting work on this prompt would "
    "plausibly do something differently, or avoid a mistake, because of this "
    "note. Sharing words or a broad topic is NOT relevance. A note about a "
    "different project, tool or situation than the prompt is not relevant "
    "unless its lesson clearly transfers to what the prompt asks. Short "
    "acknowledgements or status questions rarely make any note relevant.\n"
    'Reply with JSON only, no prose: {"relevant": true|false, "why": "<at most 20 words>"}'
)


def build_judge_messages(prompt: str, project: str | None, b: Bullet) -> list[dict]:
    home = Path(project).name if project else "unknown"
    user = (
        f"PROMPT (the user's message; the agent works in project '{home}'):\n"
        f"<<<\n{prompt[:PROMPT_CHARS]}\n>>>\n\n"
        f"NOTE ({b.mtype or 'memory'}):\nTitle: {b.title}\n{b.snippet}\n\n"
        "Is this note relevant to the prompt? JSON only."
    )
    return [{"role": "system", "content": JUDGE_SYSTEM}, {"role": "user", "content": user}]


def parse_verdict(reply: str | None) -> tuple[bool | None, str]:
    """``(relevant, why)``; ``relevant is None`` for anything malformed.

    Strict: ``relevant`` must be a JSON boolean. A reply without a parseable
    object, or with ``"relevant": "maybe"``, is *unjudged* -- never read as
    "not relevant", which would bias precision downwards.
    """
    from memee.engine.llm_extract import extract_json

    obj = extract_json(reply or "")
    if not isinstance(obj, dict) or not isinstance(obj.get("relevant"), bool):
        return None, ""
    why = obj.get("why")
    return obj["relevant"], (why if isinstance(why, str) else "")[:200]


def cache_key(prompt: str, memory_id: str, bhash: str, model: str) -> str:
    raw = json.dumps([prompt, memory_id, bhash, model], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class VerdictCache:
    """Append-only JSONL of judged verdicts, keyed by :func:`cache_key`."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.data: dict[str, dict] = {}
        if self.path.exists():
            with self.path.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and isinstance(row.get("relevant"), bool):
                        self.data[row.get("key", "")] = row

    def get(self, key: str) -> dict | None:
        return self.data.get(key)

    def put(self, row: dict) -> None:
        if not isinstance(row.get("relevant"), bool):
            return  # only real verdicts are cached; unjudged is retried next run
        self.data[row["key"]] = row
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def judge_call(messages: list[dict], endpoint, timeout: float | None = None) -> str:
    """The one LLM call seam (tests monkeypatch this)."""
    from memee.engine.session_llm import call_llm

    return call_llm(messages, endpoint=endpoint, timeout=timeout)


def find_judge_endpoint(*, base_url: str | None = None, model: str | None = None,
                        reasons: list | None = None):
    """First live session-LLM endpoint (primary, then fallback), or None."""
    from memee.engine.session_llm import endpoint_alive

    return endpoint_alive(base_url=base_url, model=model, reasons=reasons)


def judge(replays: list[Replay], *, endpoint, cache: VerdictCache,
          workers: int = 2, on_progress: Callable | None = None,
          max_consecutive_errors: int = 8, timeout: float | None = None,
          ) -> dict[tuple[int, int], dict]:
    """Verdict per ``(replay index, bullet index)`` for every routed bullet.

    Cache hits cost nothing; misses go to the endpoint, ``workers`` at a
    time. A transport error or malformed reply yields an *unjudged* row
    (``relevant=None``). Too many errors in a row (endpoint went away mid
    run) stops calling and leaves the rest unjudged.
    """
    from concurrent.futures import ThreadPoolExecutor

    model = getattr(endpoint, "model", "") or ""
    verdicts: dict[tuple[int, int], dict] = {}
    todo: list[tuple[tuple[int, int], str, list[dict], Bullet, Replay]] = []
    pending_keys: dict[str, list[tuple[int, int]]] = {}
    for ri, r in enumerate(replays):
        for bi, b in enumerate(r.bullets):
            if not b.judged_layer or not b.memory_id:
                continue
            key = cache_key(r.sample.prompt, b.memory_id, b.body_hash, model)
            hit = cache.get(key)
            if hit is not None:
                verdicts[(ri, bi)] = {**hit, "cached": True}
                continue
            if key in pending_keys:          # same pair twice in one run
                pending_keys[key].append((ri, bi))
                continue
            pending_keys[key] = [(ri, bi)]
            todo.append(((ri, bi), key, build_judge_messages(
                r.sample.prompt, r.sample.project_path, b), b, r))

    state = {"errors_in_row": 0, "stopped": False, "done": 0}

    def _one(item):
        _pos, key, msgs, b, r = item
        if state["stopped"]:
            return item, None, "skipped: endpoint stopped answering"
        try:
            reply = judge_call(msgs, endpoint, timeout)
        except Exception as exc:
            return item, None, f"error: {exc}"
        return item, reply, ""

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for item, reply, err in pool.map(_one, todo):
            _pos, key, _msgs, b, r = item
            if err:
                relevant, why = None, err[:200]
                state["errors_in_row"] += 1
                if state["errors_in_row"] >= max_consecutive_errors:
                    state["stopped"] = True
            else:
                state["errors_in_row"] = 0
                relevant, why = parse_verdict(reply)
                if relevant is None:
                    why = "malformed reply: " + (reply or "")[:120].replace("\n", " ")
            row = {
                "key": key, "memory_id": b.memory_id, "body_hash": b.body_hash,
                "model": model, "prompt_sha": hashlib.sha256(
                    r.sample.prompt.encode("utf-8")).hexdigest()[:16],
                "relevant": relevant, "why": why,
            }
            cache.put(row)
            for pos in pending_keys[key]:
                verdicts[pos] = {**row, "cached": False}
            state["done"] += 1
            if on_progress:
                on_progress(state["done"], len(todo))
    return verdicts


# ── Report ─────────────────────────────────────────────────────────────


def _prec(rel: int, judged: int) -> float | None:
    return round(rel / judged, 4) if judged else None


def build_report(replays: list[Replay], verdicts: dict | None, *, meta: dict | None = None) -> dict:
    """Volume + precision numbers. ``verdicts=None`` → volume only."""
    n = len(replays)
    with_bullets = sum(1 for r in replays if r.routed)
    gate_silent = sum(1 for r in replays if r.silent)
    errors = sum(1 for r in replays if r.compact.startswith("<replay error"))
    layer_counts = Counter()
    always_on = Counter()
    scope_counts = Counter()
    for r in replays:
        for b in r.bullets:
            if b.judged_layer:
                layer_counts[b.layer] += 1
                scope_counts[b.scope] += 1
            else:
                always_on[b.layer] += 1

    report: dict = {
        "meta": meta or {},
        "prompts_sampled": n,
        "prompts_with_routed_bullet": with_bullets,
        "silent_rate": round(1 - with_bullets / n, 4) if n else None,
        "silent_by_chitchat_gate": gate_silent,
        "replay_errors": errors,
        "routed_bullets_total": sum(layer_counts.values()),
        "routed_bullets_per_prompt": round(sum(layer_counts.values()) / n, 3) if n else None,
        "routed_bullets_by_layer": dict(layer_counts),
        "routed_bullets_by_scope": dict(scope_counts),
        "always_on_bullets_by_layer": dict(always_on),
        "project_source": dict(Counter(r.sample.project_source for r in replays)),
    }
    if verdicts is None:
        report["precision"] = None
        return report

    def bucket():
        return {"judged": 0, "relevant": 0, "unjudged": 0}

    overall = bucket()
    by_layer: dict[str, dict] = defaultdict(bucket)
    by_scope: dict[str, dict] = defaultdict(bucket)
    by_source: dict[str, dict] = defaultdict(bucket)
    shown = Counter()
    bad = Counter()
    titles: dict[str, str] = {}
    prompts_with_relevant = 0
    for ri, r in enumerate(replays):
        any_rel = False
        for bi, b in enumerate(r.bullets):
            if not b.judged_layer:
                continue
            v = verdicts.get((ri, bi))
            rel = v.get("relevant") if v else None
            for bk in (overall, by_layer[b.layer], by_scope[b.scope],
                       by_source[r.sample.project_source]):
                if rel is None:
                    bk["unjudged"] += 1
                else:
                    bk["judged"] += 1
                    bk["relevant"] += int(rel)
            if b.memory_id:
                shown[b.memory_id] += 1
                titles[b.memory_id] = b.title
                if rel is False:
                    bad[b.memory_id] += 1
            any_rel = any_rel or rel is True
        prompts_with_relevant += int(any_rel)

    def fin(d: dict) -> dict:
        return {k: {**v, "precision": _prec(v["relevant"], v["judged"])} for k, v in sorted(d.items())}

    report["precision"] = {
        **overall, "precision": _prec(overall["relevant"], overall["judged"]),
        "by_layer": fin(by_layer), "by_scope": fin(by_scope),
        "by_project_source": fin(by_source),
    }
    report["prompts_with_relevant_bullet"] = prompts_with_relevant
    report["worst_offenders"] = [
        {"memory_id": mid, "title": titles.get(mid, "")[:90],
         "shown": shown[mid], "not_relevant": cnt}
        for mid, cnt in sorted(bad.items(), key=lambda kv: (-kv[1], -shown[kv[0]], kv[0]))[:WORST_N]
    ]
    return report


def iter_pairs(replays: list[Replay], verdicts: dict | None):
    """One dict per (prompt, bullet) -- the ``--dump`` rows, diffable across runs."""
    for ri, r in enumerate(replays):
        if not r.bullets:
            yield {"prompt": r.sample.prompt, "project": r.sample.project_path,
                   "project_source": r.sample.project_source, "silent": r.silent,
                   "memory_id": None}
            continue
        for bi, b in enumerate(r.bullets):
            v = (verdicts or {}).get((ri, bi)) or {}
            yield {
                "prompt": r.sample.prompt, "project": r.sample.project_path,
                "project_source": r.sample.project_source, "silent": False,
                **{k: v_ for k, v_ in asdict(b).items() if k != "snippet"},
                "relevant": v.get("relevant") if b.judged_layer else None,
                "why": v.get("why", "") if b.judged_layer else "",
            }


def _pct(x) -> str:
    return "  n/a" if x is None else f"{100 * x:5.1f}%"


def format_report(rep: dict) -> str:
    out = []
    meta = rep.get("meta") or {}
    if meta:
        out.append("Brief relevance eval — " + ", ".join(f"{k}={v}" for k, v in meta.items()))
    out.append(f"Prompts sampled:            {rep['prompts_sampled']}")
    out.append(f"  with >=1 routed bullet:   {rep['prompts_with_routed_bullet']}")
    out.append(f"  silent rate:              {_pct(rep['silent_rate'])}"
               f"  (chit-chat gate: {rep['silent_by_chitchat_gate']})")
    if rep.get("replay_errors"):
        out.append(f"  replay errors:            {rep['replay_errors']}")
    out.append(f"Routed bullets total:       {rep['routed_bullets_total']}"
               f"  ({rep['routed_bullets_per_prompt']}/prompt)")
    out.append(f"  by layer:  {rep['routed_bullets_by_layer']}")
    out.append(f"  by scope:  {rep['routed_bullets_by_scope']}")
    out.append(f"  always-on (not judged): {rep['always_on_bullets_by_layer']}")
    out.append(f"Home project source:        {rep['project_source']}")
    p = rep.get("precision")
    if p is None:
        out.append("Precision:                  NOT MEASURED (no judge run)")
        return "\n".join(out)
    out.append(f"Precision (relevant/judged): {_pct(p['precision'])}"
               f"  [{p['relevant']}/{p['judged']}, unjudged {p['unjudged']}]")
    for title, key in (("layer", "by_layer"), ("scope", "by_scope"),
                       ("home source", "by_project_source")):
        for k, v in p[key].items():
            out.append(f"  {title:<11} {k:<14} {_pct(v['precision'])}"
                       f"  [{v['relevant']}/{v['judged']}, unjudged {v['unjudged']}]")
    out.append(f"Prompts with >=1 relevant bullet: {rep.get('prompts_with_relevant_bullet', 0)}")
    worst = rep.get("worst_offenders") or []
    if worst:
        out.append("Worst offenders (not relevant / shown):")
        for w in worst:
            out.append(f"  {w['not_relevant']:>3}/{w['shown']:<3} [mem:{w['memory_id'][:8]}] {w['title']}")
    return "\n".join(out)
