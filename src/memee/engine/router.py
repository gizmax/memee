"""Smart Knowledge Router v2: search-based, not domain-based.

v1 used hardcoded domains: task → domain → tags → filter (fragile, limited)
v2 uses existing hybrid search: task → search_memories() → done (robust, unlimited)

Why this works:
  - BM25 catches exact keywords ("timeout" in title)
  - Vector catches semantics ("request deadline" finds "timeout" pattern)
  - Tags are bonus signal, not gate (no fragmentation risk)
  - Scales with org: more memories = better matches
  - Zero configuration: no domain definitions needed

Architecture:
  Layer 0: Critical DNA — CRITICAL anti-patterns at maturity ≥ tested, always
  Layer 1: Search-routed — hybrid search on task + stack context
  Footer: Token count + search hint (~50 tokens)
  Total: ≤ ``brief_token_budget`` tokens (default 1200, MEMEE_ overridable)

v2.4.19 (audit 2026-08-23, docs/one-memory-plan.md items 1.1 / 1.3):
  * bullets carry a slice of the memory *body*, not just its title —
    the agent could previously only read headlines and had no way to
    act on them without a second round-trip;
  * the default budget moved 500 → 1200 to pay for that body text;
  * near-identical titles collapse before the budget is spent (the
    audit found 3 of 4 Layer 0 rows on a demo DB were the same
    anti-pattern), and Layer 0 now requires maturity ≥ tested so an
    unproven ``hypothesis`` never renders as "Critical".
"""

from __future__ import annotations

import json
import math
import os
import re
from difflib import SequenceMatcher
from pathlib import Path

from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session

from memee.engine import brief_terms as _bt
from memee.engine.supersede import out_of_circulation
from memee.storage.brains import brain_clause, brain_sql
from memee.storage.models import (
    AntiPattern,
    MaturityLevel,
    Memory,
    MemoryType,
    Project,
)


# R14: Maturity-gated expansion. The R10 expansion gate skipped expansion
# when the DB had no embeddings (BM25-only DBs paid -0.0265 nDCG@10 on
# the 55-q harness because the extra terms diluted lexical precision).
# Audit roadmap Item ``Maturity-gated query expansion`` adds a second
# gate: if the raw query *already* matches a CANON/VALIDATED pattern
# strongly, expansion will only dilute the win — skip it.
#
# Probe: one ``MATCH`` against ``memories_fts`` joined to ``memories``
# (filter on type=pattern AND maturity ∈ {canon, validated}) returning
# the top 3 ranks. Cost: ~1-2 ms warm; cheaper than running the
# expansion path it bypasses.
#
# Tunables (env):
#   MEMEE_MATURITY_GATED_EXPANSION ∈ {1,0}         default 0 (opt-in)
#   MEMEE_MATURITY_GATE_THRESHOLD  ∈ [0.0, 1.0]    default 0.7
#
# Default-OFF policy: the R14 A/B harness on the 207-query bench
# (``tests/r14_maturity_gated_expansion_eval.py``) measured ΔnDCG@10 =
# 0.0000 at p=1.0000 for both 0.7 and 0.85 thresholds — the gate fires
# correctly but rarely intersects with the small subset of queries
# where ``_expand_query`` would have changed the result, so the
# measured impact on this bench is null. Ship rule said: "if neither
# macro nor cluster gain crosses p<0.10, ship behind opt-in." So the
# code is committed, the env knob is exposed, and operators in
# vector-aware deployments who see different traffic mixes can flip
# it on with a one-liner. Re-enabling will be a one-line PR if a
# future bench shows the gain.
try:
    MATURITY_GATE_THRESHOLD = float(
        os.environ.get("MEMEE_MATURITY_GATE_THRESHOLD", "0.7")
    )
except ValueError:
    MATURITY_GATE_THRESHOLD = 0.7


def _sharing_filters(session):
    """F1 realm+sensitivity clauses for the shared briefing (cross-agent).

    Every layer of the briefing is knowledge one agent hands another, so the
    default sharing profile applies: professional + project realms only
    (personal withheld unless the brain policy opts in) and a sensitivity
    ceiling of ``internal``. Re-exported from ``engine.realm_filter`` so
    ``grep -rn realm_filter src/`` stays the exhaustive enforcement list.
    Returns ``[]`` (no-op) until ``storage.realms`` lands. Layer 1 inherits
    the same filter through ``search_memories``; Layers 0 / 0.5 / 0.7 build
    their own queries and apply it explicitly.
    """
    from memee.engine.realm_filter import sharing_filters

    return sharing_filters(session, scope="all-agents")


def _active_clause():
    """Staging predicate for every layer of the briefing (v2.4.21).

    Layer 1 inherits it from ``search_memories``; Layers 0 / 0.5 / 0.7
    build their own SQL and have to say so explicitly. Re-exported from
    ``storage.staging`` rather than re-derived here so ``grep -rn
    active_memories\\|active_clause src/`` remains the exhaustive list of
    places staging is enforced.
    """
    from memee.storage.staging import active_clause

    return active_clause()


def _maturity_gate_enabled() -> bool:
    """Default-OFF opt-in flag — see module-level note for the rationale.

    Accepts ``1``/``true``/``on``/``yes`` to enable; everything else (or
    unset) leaves the gate disabled.
    """
    raw = os.environ.get("MEMEE_MATURITY_GATED_EXPANSION", "0").strip().lower()
    return raw in ("1", "true", "on", "yes")


def _layer0_suppressed() -> bool:
    """True iff the always-on critical-AP block (Layer 0) must be silent.

    Symmetric with ``get_citation_footer()`` in ``citations.py``: the
    operator can silence the surface without uninstalling Memee.

      * ``MEMEE_QUIET=1``    — master cross-context shield (v2.2.1).
      * ``MEMEE_NO_LAYER0=1`` — per-channel switch added in v2.2.3,
                                introduced because Layer 0 is the only
                                briefing block that fires uncondition-
                                ally regardless of search results.

    Any non-empty value of either env var counts as set, matching the
    convention used by ``MEMEE_NO_FOOTER`` / ``MEMEE_NO_DIGEST`` etc.
    """
    return bool(
        os.environ.get("MEMEE_QUIET") or os.environ.get("MEMEE_NO_LAYER0")
    )


def _layer05_suppressed() -> bool:
    """True iff the authoritative-pinned block (Layer 0.5) must be silent.

    New in v2.3.1. Symmetric with ``_layer0_suppressed()`` so an operator
    can silence the pinned surface independently of the critical-AP
    block:

      * ``MEMEE_QUIET=1``     — master cross-context shield.
      * ``MEMEE_NO_PINNED=1`` — per-channel switch for Layer 0.5.

    Rationale: a user pinning a sensitive org policy (e.g. "PII never to
    logs") may want it visible across all sessions, while another user
    finds the policy redundant for personal projects. Per-channel kill
    switches preserve agency.
    """
    return bool(
        os.environ.get("MEMEE_QUIET") or os.environ.get("MEMEE_NO_PINNED")
    )

def _conscience_suppressed() -> bool:
    """True iff the conscience block (Layer 0.8) must be silent.

    Symmetric with ``_layer0_suppressed()`` / ``_layer05_suppressed()`` so an
    operator can mute the "this went wrong before" surface on its own:

      * ``MEMEE_QUIET=1``         — master cross-context shield.
      * ``MEMEE_NO_CONSCIENCE=1`` — per-channel switch for Layer 0.8.

    Any non-empty value counts as set, matching the convention used by
    ``MEMEE_NO_LAYER0`` / ``MEMEE_NO_PINNED`` / ``MEMEE_NO_FOOTER``.
    """
    return bool(
        os.environ.get("MEMEE_QUIET") or os.environ.get("MEMEE_NO_CONSCIENCE")
    )


def _layer1_min_informative_tokens() -> int:
    """Relevance floor for task-driven routing (env ``MEMEE_BRIEF_MIN_SCORE``).

    A per-prompt hook fires on *every* keystroke-to-answer, including pure
    chit-chat ("co dál?", "ok", "thanks", "pokračuj") that carries no task
    signal at all. Before this floor, an empty-signal prompt still searched
    on its raw text — a filler word could BM25-match a handful of memories
    (often another project's, since there is no real query to scope them
    by) and the hook rendered them as if they were routed on purpose.

    Default 1: a task needs at least one word that survives
    ``_informative_terms`` (stopwords + the closed chit-chat filler list
    stripped) before Layer 1 runs a search at all. ``MEMEE_BRIEF_MIN_SCORE=0``
    disables the floor (restores the pre-fix behaviour: any non-empty
    prompt is searched verbatim); raising it demands more than one
    informative word before routing fires. Never raises on a bad value —
    falls back to the default, same convention as ``default_token_budget``.
    """
    try:
        return max(0, int(os.environ.get("MEMEE_BRIEF_MIN_SCORE", "1")))
    except ValueError:
        return 1


# ── Per-prompt relevance gate (2026-11 audit) ─────────────────────────
#
# Measured on a real brain: the per-prompt hook was ~1% useful because
# (a) one-word prompts ("stav?") still searched, (b) BM25 matched a token
# that only appeared inside another project's branch name
# ("hartmann/stav-opravy-A"), and (c) a memory scoped to *another* project
# needed no more evidence than a home one. All three knobs apply to the
# per-prompt path only (``smart_briefing(per_prompt=True)``); an explicit
# ``get_briefing`` / ``memee brief --task`` is unchanged.
#
#   MEMEE_BRIEF_PROMPT_MIN_TERMS   informative terms a prompt needs before
#                                  Layer 1 runs at all (default 2; 0/1 = old floor)
#   MEMEE_BRIEF_FOREIGN_MIN_TERMS  distinct informative terms that must hit
#                                  the title/tags of a memory scoped to a
#                                  different project (default 2)
#   MEMEE_BRIEF_PROMPT_GATE        0 disables the whole per-prompt gate
#   MEMEE_BRIEF_PASTE_CHARS        chars of a <pasted_content> block kept
#                                  for routing (default 200; see brief_trim)
#   MEMEE_BRIEF_PROMPT_CHARS       chars of the prompt routed on (default 600)
#   MEMEE_BRIEF_PROMPT_MAX_TERMS   informative terms the gate counts (default 16)
#
# The gate counts the prompt's own words (``brief_terms.prompt_terms``),
# never the query expansion, and judges "foreign" against the project's
# stack tags only.

_env_int = _bt.env_int
_prompt_gate_enabled = _bt.prompt_gate_enabled


def _prompt_min_terms() -> int:
    return _env_int("MEMEE_BRIEF_PROMPT_MIN_TERMS", _bt.DEFAULT_PROMPT_MIN_TERMS)


def _foreign_min_terms() -> int:
    return _env_int("MEMEE_BRIEF_FOREIGN_MIN_TERMS", 2)


# ── Semantic relevance gate (per-prompt path, vectors available) ──
#
# A short prompt carries few words, so BM25 matched on incidental ones: of 45
# sampled (prompt -> routed memory) pairs about a quarter were related.
# Where the prompt can be embedded (the running server keeps the model warm;
# the per-prompt CLI path runs --fast and never gets here), every task-routed
# memory -- Layer 1 and the Layer 0.8 conscience -- must ALSO clear a cosine
# floor between the prompt (``embed_query``) and its stored embedding. It is
# a second condition next to the lexical gate, never a way in: on a copy of
# a real brain (Qwen3-Embedding-0.6B @ 256, 160 real hook prompts) the
# semantic top hits at cosine >= 0.60 were about half unrelated "hub"
# memories, so vector similarity alone does not route. A memory without a
# usable embedding is not shown per-prompt: there is nothing to vouch for it
# but the lexical match this gate exists to distrust.
#
# DEFAULT_SEMANTIC_MIN = 0.50: of 38 hand-labelled (prompt -> lexically
# routed memory) pairs, all 23 unrelated ones scored < 0.50 (max 0.482) and
# 8 of the 15 related ones scored >= 0.50 (related median 0.47, unrelated
# median 0.37). Conservative on purpose -- silence beats a wrong bullet; it
# is a knob to re-calibrate with ``memee eval brief``.
#
#   MEMEE_BRIEF_SEMANTIC_MIN   cosine floor (see DEFAULT_SEMANTIC_MIN for how
#                              it was picked); 0 switches the gate off
#   MEMEE_BRIEF_SEMANTIC_FOREIGN_MIN
#                              floor for another project's memory (default:
#                              the floor + 0.05); on top of the lexical
#                              foreign-title bar

DEFAULT_SEMANTIC_MIN = 0.50
_FOREIGN_SEMANTIC_MARGIN = 0.05


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _semantic_min() -> float:
    return max(0.0, _env_float("MEMEE_BRIEF_SEMANTIC_MIN", DEFAULT_SEMANTIC_MIN))


def _semantic_foreign_min(floor: float) -> float:
    raw = os.environ.get("MEMEE_BRIEF_SEMANTIC_FOREIGN_MIN")
    if raw is not None:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return floor + _FOREIGN_SEMANTIC_MARGIN


def _prompt_vector(task: str):
    """Unit-length ``embed_query`` vector of the prompt, or ``None``."""
    try:
        from memee.engine.embeddings import embed_query

        vec = embed_query(task)
    except Exception:
        return None
    if not vec:
        return None
    norm = math.sqrt(sum(x * x for x in vec))
    if norm == 0.0:
        return None
    return [x / norm for x in vec]


def _one_projects(memory) -> bool:
    from memee.engine.scope import SCOPE_PROJECT, scope_label

    return scope_label(memory) == SCOPE_PROJECT


def _title_hits(task: str, memory) -> int:
    from memee.engine.brief_terms import prompt_terms

    title = set(re.findall(r"\w+", (memory.title or "").lower()))
    return len({t.lower() for t in prompt_terms(task)} & title)


def _memory_similarity(qvec, memory) -> float | None:
    """Cosine of the prompt vector with the memory's stored embedding.

    ``None`` when the memory has no embedding or one of another dimension
    (a model/dim swap not yet re-embedded) — the caller treats that as
    "cannot vouch for it".
    """
    emb = getattr(memory, "embedding", None)
    if isinstance(emb, str):
        try:
            emb = json.loads(emb)
        except ValueError:
            return None
    if not isinstance(emb, list) or len(emb) != len(qvec):
        return None
    try:
        norm = math.sqrt(sum(float(x) * float(x) for x in emb))
        if norm == 0.0:
            return None
        return sum(float(a) * b for a, b in zip(emb, qvec)) / norm
    except (TypeError, ValueError):
        return None


def _norm_ident(s: str) -> str:
    """Lowercase alphanumerics only: "Hartmann-Method" == "HartmannMethod"."""
    return re.sub(r"[\W_]+", "", (s or "").lower())


#: Trailing letters a 4+-char term may carry and still count as a word hit.
_MAX_SUFFIX = 3


def _identifier_free_hit(term: str, text_lower: str) -> bool:
    """True when ``term`` occurs as a standalone word in ``text_lower`` -- not
    glued into an identifier (``stav-opravy-C``, ``feat/stav``, ``a_stav``,
    ``stav.json``). FTS5 splits on those separators, so BM25 happily counts
    them; a human reading "what's the stav" would not call that a match.

    A term may carry a short inflectional ending ("test" -> "tests" /
    "testing", "stav" -> "stavu"): up to
    ``_MAX_SUFFIX`` trailing letters, and only for a term of 4+ chars. A
    3-char term must stand alone, or "api" would match "the apiary"."""
    glue = "-_/\\@#"
    for m in re.finditer(re.escape(term), text_lower):
        a, b = m.start(), m.end()
        before = text_lower[a - 1] if a else " "
        if before.isalnum() or before in glue:
            continue
        if b < len(text_lower) and text_lower[b].isalnum():
            end = b
            while end < len(text_lower) and text_lower[end].isalnum():
                end += 1
            if len(term) < 4 or end - b > _MAX_SUFFIX:
                continue
            b = end
        after = text_lower[b] if b < len(text_lower) else " "
        nxt = text_lower[b + 1] if b + 1 < len(text_lower) else " "
        if after in glue and nxt.isalnum():
            continue
        if after == "." and nxt.isalnum():
            continue
        return True
    return False


def _match_profile(memory, terms: set[str]) -> tuple[set[str], set[str]]:
    """(title+tag hits, identifier-free body hits) among ``terms``."""
    head_words = {
        w.lower() for w in _WORD_RE.findall(memory.title or "")
    }
    for t in memory.tags or []:
        head_words.add(str(t).lower())
        head_words.update(w.lower() for w in _WORD_RE.findall(str(t)))
    head = {t for t in terms if t in head_words or any(
        len(t) >= 5 and w.startswith(t[:5]) and abs(len(w) - len(t)) <= 3
        for w in head_words
    )}
    body_l = (memory.content or "").lower()
    body = {t for t in terms - head if _identifier_free_hit(t, body_l)}
    return head, body


def _other_project_names(session: Session, home: "Project | None", project_path: str | None) -> set[str]:
    """Normalised names/path basenames of registered projects other than the
    one being briefed. A memory tagged with one of them is that project's."""
    home_keys: set[str] = set()
    if home is not None:
        home_keys.add(_norm_ident(home.name))
    if project_path:
        home_keys.add(_norm_ident(Path(project_path).name))
    names: set[str] = set()
    for pid, name, path in session.query(Project.id, Project.name, Project.path):
        if home is not None and pid == home.id:
            continue
        for raw in (name, Path(path).name if path else ""):
            k = _norm_ident(raw)
            if len(k) >= 4 and k not in home_keys:
                names.add(k)
    return names


def _is_foreign_memory(memory, home_id, other_names: set[str], home_vocab: set[str]) -> bool:
    """Scoped to a project other than the briefed one: linked only to other
    projects, or tagged with another registered project's name (and not with
    the home project's own vocabulary)."""
    linked = {pm.project_id for pm in (memory.projects or [])}
    if linked:
        return home_id not in linked
    tags = {str(t).lower() for t in (memory.tags or [])}
    if tags & home_vocab:
        return False
    if any(_norm_ident(t) in other_names for t in tags):
        return True
    # Most memories carry no project link and generic tags; their project
    # lives in the title ("DocBridge ukazuje ..."). A title word naming
    # another registered project scopes it there (``other_names`` already
    # leaves the home project out). Task words are not checked here: a
    # prompt sharing an ordinary title word doesn't make it home's.
    # Names are matched as word n-grams too: "Contoso Brand" normalises to
    # "contosobrand", which no single title word ever equals.
    words = [_norm_ident(w) for w in re.findall(r"[\w.-]+", memory.title or "")]
    words = [w for w in words if w]
    grams = {
        "".join(words[i:i + n])
        for n in range(1, _PROJECT_NAME_MAX_WORDS + 1)
        for i in range(len(words) - n + 1)
    }
    return bool(grams & other_names)


#: Longest project name, in words, that a title n-gram is checked against.
_PROJECT_NAME_MAX_WORDS = 4


# ── Layer 0.8 "conscience" tunables ───────────────────────────────────
#
# Thresholds mirror ``engine/insight.py`` and dream's failure-driven
# revision pass so the three surfaces agree on what "failing" means; they
# are restated here rather than imported so the router keeps no dependency
# on the reporting layer.
CONSCIENCE_MAX_BULLETS = 3
CONSCIENCE_MIN_INVALIDATIONS = 3
CONSCIENCE_FAILING_RATIO = 0.5
# Candidate pool pulled from SQL before the relevance filter runs. Failing
# lessons and self-contradicting rows are both rare (a healthy brain has
# none), so a flat cap is cheaper than pushing relevance into SQL.
CONSCIENCE_CANDIDATE_LIMIT = 50
# Relevance floor. Scoring is 3 (tag hit) / 2 (title hit) / 1 (body hit)
# per task term, so 2 means "the title or a tag matched", or the body
# matched on two independent terms. One incidental word in a long body is
# not enough to spend a warning line on.
CONSCIENCE_MIN_RELEVANCE = 2
CONSCIENCE_TITLE_CHARS = 80
CONSCIENCE_PAIR_TITLE_CHARS = 55

# Stopwords, the chit-chat filler list and the tokenizer live in the
# stdlib-only ``engine.brief_terms`` so ``cli.brief`` can decide "chit-chat"
# before importing SQLAlchemy. Re-exported under the old private names
# (``engine.behavioral`` and the tests import them from here).
_CONSCIENCE_STOPWORDS = _bt.CONSCIENCE_STOPWORDS
_CHITCHAT_FILLERS = _bt.CHITCHAT_FILLERS
_WORD_RE = _bt.WORD_RE


def _informative_terms(task: str) -> set[str]:
    """Vocabulary the task actually carries signal in — after language-
    agnostic noise removal.

    Reuses ``_expand_query`` -- the same 69-pattern expansion Layer 1's
    search runs on -- so "optimize the database" also matches a lesson
    titled around indexing or N+1, not just one containing the literal
    word "database". Returns ``set()`` for an empty task (Layer 0.8's
    conscience and the pinned-policy scope gate both key silence off
    that), and also for a non-empty task that is pure chit-chat ("co
    dále?", "thanks", "pokračuj") once ``_CONSCIENCE_STOPWORDS`` and
    ``_CHITCHAT_FILLERS`` are subtracted — the router's relevance floor
    (``smart_briefing``'s ``is_chitchat``) uses exactly this emptiness to
    decide that Layer 1 has nothing to route.

    Shared by three surfaces that all ask "does this task mean anything":
    Layer 0.8's conscience, Layer 0.5's pinned-policy tag-overlap gate, and
    Layer 1's chit-chat floor — one vocabulary, one definition of "noise".
    """
    if not task or not task.strip():
        return set()
    expanded = _expand_query(task)
    terms = {
        tok.lower()
        for tok in _WORD_RE.findall(expanded)
        if len(tok) >= 3
    }
    return terms - _CONSCIENCE_STOPWORDS - _CHITCHAT_FILLERS


# Backward-compatible alias: Layer 0.8 predates the generalised name and
# every comment in that section still says "conscience terms".
_conscience_terms = _informative_terms


def _conscience_relevance(memory, terms: set[str]) -> int:
    """How strongly ``memory`` relates to the task terms (0 = unrelated).

    Tag hits outrank title hits outrank body hits, which is the same
    precedence Layer 0.5's tag-overlap gate and Layer 1's ranking use.
    """
    if not terms:
        return 0
    title = _clean_body(getattr(memory, "title", "") or "").lower()
    tags = {str(t).lower() for t in (getattr(memory, "tags", None) or [])}
    body = _clean_body(getattr(memory, "content", "") or "")[:600].lower()
    score = 0
    for term in terms:
        if term in tags:
            score += 3
        elif _keyword_matches(title, term):
            score += 2
        elif _keyword_matches(body, term):
            score += 1
    return score


def _conscience_ref(memory) -> str:
    """Bare ``[mem:abcd1234]`` handle for a conscience bullet.

    Layer 0.8 deliberately does NOT use ``_evidence_prefix``: a failing
    lesson's confidence and maturity are exactly the numbers that are in
    doubt, so rendering "canon 91%" next to "it failed 4x" would be a
    mixed signal. The resolvable handle (``memee cite``) is all the
    provenance the line needs.
    """
    from memee.engine.citations import short_hash

    h = short_hash(getattr(memory, "id", "") or "")
    return f"[mem:{h}]" if h else ""


def _failing_ratio(memory) -> float:
    """Share of this memory's evidence that says it did not hold."""
    val = int(getattr(memory, "validation_count", 0) or 0)
    inval = int(getattr(memory, "invalidation_count", 0) or 0)
    total = val + inval
    return (inval / total) if total else 0.0


def _conscience_candidates(
    session: Session, task: str, exclude_ids: set[str]
) -> list[dict]:
    """Plan Layer 0.8: what has already gone wrong on *this* task.

    Returns at most ``CONSCIENCE_MAX_BULLETS`` entries, each a dict of

        {"memory": Memory, "text": str, "claim": set[str]}

    where ``claim`` is every memory id the entry speaks for (both halves
    of a contradiction, so neither side is then re-rendered on its own).
    The caller reserves the claimed ids before Layer 0.7 runs and renders
    the text afterwards; planning early is what stops the canon re-check
    block from spending a bullet on a row the conscience is about to
    describe far more precisely.

    Two signals, in priority order:

      1. **Failing lessons** — ``invalidation_count >= 3`` and at least
         half of the evidence says the lesson did not hold. Dream's
         failure-driven revision eventually rewrites these, but that is a
         nightly pass and the agent is about to act now.
      2. **Unresolved contradictions** — ``has_conflict=True`` with a
         named ``contradicts`` counterparty. Canon that disagrees with
         itself cannot be applied blind, and neither half on its own
         reveals the clash.

    Critical anti-patterns are deliberately *not* a third signal: Layer 0
    already renders them unconditionally and passes its ids in through
    ``exclude_ids``.

    Every query goes through the same chokepoint as the other layers —
    ``_active_clause()`` (staging), ``brain_clause()`` (namespace) and
    ``_sharing_filters()`` (realm + sensitivity) — including the re-fetch
    of a contradiction's counterparty, which is reached through a raw FK
    that respects none of the three on its own.
    """
    terms = _conscience_terms(task)
    if not terms:
        # No task, no relevance signal. Silence beats "every failing
        # lesson you ever recorded" in the block the agent always reads.
        return []

    from memee.storage.models import MemoryConnection

    scope_filters = (
        Memory.maturity != MaturityLevel.DEPRECATED.value,
        _active_clause(),
        brain_clause(),
        *_sharing_filters(session),
    )

    # — signal 1: lessons the evidence says are failing —
    failing: list[tuple[int, float, Memory]] = []
    failing_rows = (
        session.query(Memory)
        .filter(
            Memory.invalidation_count >= CONSCIENCE_MIN_INVALIDATIONS,
            *scope_filters,
        )
        .order_by(Memory.invalidation_count.desc())
        .limit(CONSCIENCE_CANDIDATE_LIMIT)
        .all()
    )
    for m in failing_rows:
        if m.id in exclude_ids:
            continue
        ratio = _failing_ratio(m)
        if ratio < CONSCIENCE_FAILING_RATIO:
            continue
        score = _conscience_relevance(m, terms)
        if score < CONSCIENCE_MIN_RELEVANCE:
            continue
        failing.append((score, ratio, m))
    failing.sort(
        key=lambda row: (row[0], row[1], int(row[2].invalidation_count or 0)),
        reverse=True,
    )

    # — signal 2: canon at war with itself —
    conflicts: list[tuple[int, Memory, Memory]] = []
    conflict_rows = (
        session.query(Memory)
        .filter(Memory.has_conflict.is_(True), *scope_filters)
        .order_by(Memory.confidence_score.desc())
        .limit(CONSCIENCE_CANDIDATE_LIMIT)
        .all()
    )
    paired: set[str] = set()
    for m in conflict_rows:
        if m.id in exclude_ids or m.id in paired:
            continue
        score = _conscience_relevance(m, terms)
        if score < CONSCIENCE_MIN_RELEVANCE:
            continue
        edge = (
            session.query(MemoryConnection)
            .filter(
                MemoryConnection.relationship_type == "contradicts",
                or_(
                    MemoryConnection.source_id == m.id,
                    MemoryConnection.target_id == m.id,
                ),
            )
            .first()
        )
        if edge is None:
            # Flagged with no counterparty on the graph. ``_bullet``
            # already tags such a row wherever it surfaces; a conscience
            # line that cannot name the other side adds nothing.
            continue
        other_id = edge.target_id if edge.source_id == m.id else edge.source_id
        if other_id in exclude_ids:
            continue
        other = (
            session.query(Memory)
            .filter(Memory.id == other_id, *scope_filters)
            .first()
        )
        if other is None:
            continue
        paired.add(m.id)
        paired.add(other.id)
        conflicts.append((score, m, other))
    conflicts.sort(key=lambda row: row[0], reverse=True)

    # — render text —
    # Failing lessons first: "you tried this and it broke" is more
    # actionable than "two rules disagree".
    out: list[dict] = []
    for _score, _ratio, m in failing:
        title = _truncate(_clean_body(m.title or ""), CONSCIENCE_TITLE_CHARS)
        inval = int(m.invalidation_count or 0)
        ref = _conscience_ref(m)
        out.append({
            "memory": m,
            "text": (
                f'You tried "{title}" before — it failed {inval}× {ref}'
            ).rstrip(),
            "claim": {m.id},
        })
    for _score, m, other in conflicts:
        a = _truncate(
            _clean_body(m.title or ""), CONSCIENCE_PAIR_TITLE_CHARS
        )
        b = _truncate(
            _clean_body(other.title or ""), CONSCIENCE_PAIR_TITLE_CHARS
        )
        ref = _conscience_ref(m)
        out.append({
            "memory": m,
            "text": (
                f'Your canon disagrees with itself here: "{a}" ↔ "{b}" '
                f'— unresolved {ref}'
            ).rstrip(),
            "claim": {m.id, other.id},
        })
    return out[:CONSCIENCE_MAX_BULLETS]


# Approximate tokens per memory line (legacy sentinel — kept for backward-compat
# in tests that imported the symbol; real accounting uses _count_tokens below).
TOKENS_PER_LINE = 15

# Fallback used when pydantic settings can't be constructed (a bad
# MEMEE_ env value shouldn't take the briefing down).
DEFAULT_TOKEN_BUDGET = 1200

# Layer 0 renders at most this many critical anti-patterns. Was an SQL
# ``LIMIT 3``; the limit now sits *after* the near-duplicate collapse so
# three duplicates of one anti-pattern no longer consume the whole block.
LAYER0_MAX_BULLETS = 3

# Near-duplicate threshold for the briefing-wide title collapse. Matches
# the quality gate's dedup family (SequenceMatcher over normalised
# titles); slightly looser than the gate's 0.88 write-time threshold
# because a read-time false merge only costs one bullet, while the
# write-time one costs a memory.
DEDUP_TITLE_THRESHOLD = 0.85


def default_token_budget() -> int:
    """Resolve the briefing token budget from settings (``MEMEE_`` env).

    Read at call time, not import time, so ``MEMEE_BRIEF_TOKEN_BUDGET``
    set by a hook (or monkeypatched in a test) is honoured without a
    process restart.
    """
    try:
        from memee.config import get_settings

        value = int(get_settings().brief_token_budget)
    except Exception:
        return DEFAULT_TOKEN_BUDGET
    return value if value > 0 else DEFAULT_TOKEN_BUDGET


def _bullet_content_chars() -> int:
    """Max characters of memory body rendered inline in a bullet.

    ``MEMEE_BULLET_CHARS=0`` restores the pre-v2.4.19 title-only bullet
    for operators running very tight budgets.
    """
    try:
        return max(0, int(os.environ.get("MEMEE_BULLET_CHARS", "200")))
    except ValueError:
        return 200


# Tags that mark a row as a navigation node rather than knowledge: the
# importer's ``consolidated`` topic blobs and the ``index`` parents that
# ``engine.decompose`` (or the plan 4.5 split) leaves behind. Layer 1 never
# renders these as bullets — their atomic children carry the knowledge.
_NAVIGATION_TAGS = frozenset({"consolidated", "index"})
#: Memory types Layer 1 renders as knowledge bullets (warnings are separate).
_LAYER1_KNOWLEDGE_TYPES = frozenset({MemoryType.PATTERN.value, MemoryType.DECISION.value})

# Markdown noise strippers. Memory bodies are written by agents and
# routinely contain fences, headings, and list markers; none of that
# survives a one-line bullet, and a stray ``#`` or backtick in the
# middle of a briefing line just reads as corruption.
_MD_FENCE_RE = re.compile(r"```.*?```", re.S)
_MD_LINK_RE = re.compile(r"\[([^\]\n]+)\]\([^)\n]*\)")
_MD_LIST_RE = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]+", re.M)
_MD_HEADING_RE = re.compile(r"^[ \t]*#{1,6}[ \t]*", re.M)
_MD_QUOTE_RE = re.compile(r"^[ \t]*>+[ \t]*", re.M)
# Deliberately narrow: backticks, emphasis runs, strikethrough. NOT ``_``
# (``correlation_id`` would become ``correlationid``), NOT bare ``>``
# (``?cursor=<token>`` would lose its bracket), NOT ``|``. Memory bodies
# are mostly prose about code; mangling identifiers costs more than
# leaving the odd stray character in.
_MD_NOISE_RE = re.compile(r"`+|\*{1,3}|~~")


def _clean_body(raw: str) -> str:
    """Flatten a memory body to a single line of prose."""
    if not raw:
        return ""
    text = _MD_FENCE_RE.sub(" ", raw)
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _MD_HEADING_RE.sub("", text)
    text = _MD_QUOTE_RE.sub("", text)
    text = _MD_LIST_RE.sub("", text)
    text = _MD_NOISE_RE.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def _truncate(text: str, limit: int) -> str:
    """Cut ``text`` to ``limit`` chars on a sentence, else word, boundary."""
    if limit <= 0 or len(text) <= limit:
        return text
    window = text[: limit + 1]
    # Prefer a sentence boundary if one lands in the back half of the
    # window — a complete sentence beats a truncated one every time.
    sentence_end = max(
        window.rfind(". "), window.rfind("! "), window.rfind("? ")
    )
    if sentence_end >= limit // 2:
        return window[: sentence_end + 1]
    cut = window.rfind(" ")
    if cut < limit // 2:
        cut = limit
    return window[:cut].rstrip(" ,;:-") + "…"


def _snippet(memory, title: str = "") -> str:
    """Short body excerpt for a briefing bullet.

    Prefers the curated ``summary`` column; falls back to the first
    ``MEMEE_BULLET_CHARS`` characters of ``content``. Returns ``""``
    when the body adds nothing over the title (a large share of
    recorded memories set ``content == title``), so a bullet never
    repeats itself.
    """
    limit = _bullet_content_chars()
    if limit <= 0:
        return ""
    from memee.engine.gloss import own_summary

    body = _clean_body(own_summary(memory))
    if not body:
        body = _clean_body(getattr(memory, "content", "") or "")
    if not body:
        return ""

    head = _clean_body(title or getattr(memory, "title", "") or "")
    if head:
        # ``content`` frequently opens by restating the title; drop the
        # echo and keep whatever follows it.
        if body.lower().startswith(head.lower()):
            body = body[len(head):].lstrip(" .:—-–")
        elif body.strip(" .").lower() == head.strip(" .").lower():
            return ""
    if not body:
        return ""

    out = _truncate(body, limit)
    # A bullet ending in ':' is indistinguishable from a section header
    # for ``cli._to_compact``, which drops those lines. Never end there.
    if out.endswith(":"):
        out = out[:-1].rstrip() + "…"
    return out


def _count_tokens(text: str) -> int:
    """Conservative token estimator: ~4 chars per token (Claude rule of thumb).

    Counts every character in the joined text — headers, blank lines, prefixes,
    severity badges, footer — nothing is free. Anchors the budget to reality
    instead of a flat per-line guess that drifted 4-6x low.
    """
    if not text:
        return 0
    return len(text) // 4


def _lines_current() -> bool:
    try:
        from memee.config import get_settings

        return bool(get_settings().brief_lines_current)
    except Exception:
        return True


def _evidence_prefix(memory, dated: bool = False) -> str:
    """Verifiable provenance tag for a briefing bullet.

    Renders e.g. ``[mem:a1b2c3d4 · canon 91%]`` — an 8-char citation
    handle (resolvable with ``memee cite``) plus maturity + confidence.
    A concrete resolved handle, never a fill-in template, so it reads as
    *attributed canon state* rather than an unsigned imperative —
    the signal Anthropic-trained models use to separate organizational
    memory from prompt injection (OWASP LLM01).

    Crucially this is attribution, NOT instruction: it labels Memee's own
    rows and never asks the model to emit a token. That is the distinction
    the v2.2.1 footer rewrite missed — the old footer *demanded* the agent
    produce ``[mem:xxx]`` tokens (an imperative toward the model = injection
    signal), whereas a self-applied provenance prefix only describes where
    a fact came from. Returns ``""`` when the row has no id (defensive;
    callers fall back to the bare title).
    """
    from memee.engine.citations import short_hash

    h = short_hash(getattr(memory, "id", "") or "")
    if not h:
        return ""
    conf = getattr(memory, "confidence_score", None) or 0.0
    mat = getattr(memory, "maturity", None) or "?"
    when = getattr(memory, "created_at", None) if dated else None
    return f"[mem:{h} · {mat} {conf:.0%}{f' · {when:%Y-%m-%d}' if when else ''}]"


def _bullet(glyph: str, memory, title: str | None = None, *, current: bool = True) -> str:
    """Render a briefing bullet with its evidence prefix and body excerpt.

    ``glyph`` is the layer marker (``•`` critical, ``→`` pinned, ``?``
    re-check, ``✓`` pattern, ``[SEV]`` warning). The prefix sits between
    glyph and title so that even after the compact path strips section
    headers, every surviving line still carries its own provenance.

    v2.4.19: the bullet continues past the title with an em-dash and a
    ``MEMEE_BULLET_CHARS`` (default 200) excerpt of ``summary`` /
    ``content``. Deliberately ONE line: ``cli._to_compact`` trims the
    briefing line-by-line and caps at 7 bullets, so a title line plus an
    indented body line would burn two bullet slots and could be split
    apart mid-trim, orphaning the body from its handle. The handle
    (``[mem:…]``) stays the route back to the full text via
    ``memee show`` / ``memory_get``.
    """
    from memee.engine.quality_gate import sanitize_title

    prefix = _evidence_prefix(memory, dated=current)
    # Defence in depth (audit HIGH-4): a title carrying a newline renders a
    # *second* line that ``telemetry.routed_hashes`` reads back as its own
    # bullet — a memory could nominate any other memory (or itself, from the
    # always-shown critical layer) as task-routed and have the outcome loop
    # credit it. The write path normalises titles now; this flattens whatever
    # is already in the store, and whatever a caller hands in directly.
    text = sanitize_title(title if title is not None else memory.title)
    body = _snippet(memory, title=text)
    if body:
        text = f"{text} — {body}"
    # Write-time contradiction flag (plan 4.2): tell the agent this row
    # clashes with existing canon so it doesn't apply it blind. The
    # counterparty edge is on the graph; the bullet only needs to warn.
    from memee.team import label, opposite

    if getattr(memory, "has_conflict", False):
        text = f"{text} [{opposite(memory) or '⚠ conflicts with existing canon'}]"

    if who := label(memory):
        text = f"{text} [{who}]"
    # What a newer note changed about this one (engine/currency).
    if current:
        from memee.engine.currency import warning

        if note := warning(memory):
            text = f"{text} [{note}]"
    line = f"  {glyph} {prefix} {text}" if prefix else f"  {glyph} {text}"
    # One bullet is one line, unconditionally — the excerpt is cleaned by
    # ``_clean_body`` but a caller-supplied title never passed through it.
    return sanitize_title(line)


class _TitleDeduper:
    """Collapse near-identical titles across the whole briefing.

    The audit (docs/ozbrain-gap-audit.md, 2026-08-23) found a demo DB
    where 3 of the 4 Layer 0 rows were the same anti-pattern recorded
    under trivially different titles — the agent burned its critical
    block on one fact. Titles are normalised with the quality gate's
    ``_normalize_title`` (lowercase, stopwords out, order-independent
    word set) and compared with ``SequenceMatcher``, the same family
    the write-time dedup uses; the first row a layer offers wins, and
    layers are already ordered by confidence/maturity/relevance.

    State is briefing-wide, so a Layer 1 search hit that restates a
    Layer 0 warning is dropped too — the existing id-based de-dup only
    caught the literally-same row.
    """

    def __init__(self, threshold: float = DEDUP_TITLE_THRESHOLD):
        self.threshold = threshold
        self._kept: list[tuple[str, bool]] = []
        self._kept_raw: set[str] = set()

    def accept(self, memory) -> bool:
        """True (and remembers the title) iff ``memory`` is not a near-dup."""
        from memee.engine.quality_gate import _forbids, _normalize_title, _raw_title_key

        title = getattr(memory, "title", "") or ""
        norm = _normalize_title(title)
        if not norm:
            # A title that normalises away is all stopwords ("no, never do
            # it"). The old rule ("never collapse those") let the transcript
            # miner's identical mined corrections all survive into one
            # briefing. Fall back to an exact raw-key match instead (plan #6).
            raw = _raw_title_key(title)
            if not raw:
                return True
            if raw in self._kept_raw:
                return False
            self._kept_raw.add(raw)
            return True
        forbids = _forbids(title)
        for seen, seen_forbids in self._kept:
            if forbids == seen_forbids and \
                    SequenceMatcher(None, norm, seen).ratio() > self.threshold:
                return False
        self._kept.append((norm, forbids))
        return True


# Stack exclusion: filter out memories from completely unrelated stacks
_UNRELATED_TAGS = {
    "python": {"react", "swift", "swiftui", "kotlin", "angular", "vue",
               "hooks", "jsx", "ios", "android", "jetpack"},
    "react": {"swift", "swiftui", "kotlin", "django", "flask",
              "ios", "android", "jetpack", "coredata"},
    "swift": {"react", "typescript", "django", "flask", "fastapi",
              "kotlin", "hooks", "jsx", "android", "jetpack"},
    "kotlin": {"react", "swift", "swiftui", "django", "flask",
               "fastapi", "hooks", "jsx", "ios", "coredata"},
    "go": {"react", "swift", "kotlin", "django", "flask",
            "hooks", "jsx", "ios", "android"},
}


# Layer 1 "stay home" rule (2026-09-10): a memory linked to other projects
# only, still below ``validated``, is that project's private hypothesis until
# it matures. Measured on the real brain: two Godot terrain anti-patterns
# (hypothesis, linked only to a game project) surfaced as ``[MEDIUM]``
# warnings for "add a REST endpoint" on the Memee repo.
_STAY_HOME_MATURITIES = frozenset({
    MaturityLevel.HYPOTHESIS.value,
    MaturityLevel.TESTED.value,
})


def smart_briefing(
    session: Session,
    project_path: str | None = None,
    task: str = "",
    token_budget: int | None = None,
    use_vectors: bool = True,
    per_prompt: bool = False,
    select: str = "",
) -> str:
    """Generate a token-budgeted briefing using hybrid search.

    ``select`` says who chooses among the found notes (``engine/brief_pick``):
    ``model``, ``rule`` or ``off`` (search order). Empty: ``off`` per prompt
    and without a task, else ``MEMEE_BRIEF_SELECT`` (default ``model``).

    ``per_prompt=True`` (the UserPromptSubmit hook) turns on the stricter
    relevance gate -- see ``MEMEE_BRIEF_PROMPT_MIN_TERMS`` /
    ``MEMEE_BRIEF_FOREIGN_MIN_TERMS`` above.

    ``use_vectors=False`` is the hook fast path: Layer 1 runs lexical only
    (BM25 + tag graph), so no embedding model and no cross-encoder is ever
    loaded. Measured on a real brain, the per-prompt hook dropped from
    ~7 s to well under a second while surfacing the same rows — a
    sentence-transformers load on *every* UserPromptSubmit is latency the
    user feels on every keystroke-to-answer, and hooks cannot amortise it.

    No hardcoded domains. Just searches organizational memory
    for whatever is relevant to the task + project stack.

    Layer 0: Critical anti-patterns at maturity ≥ tested (always)
    Layer 1: Search results for task (hybrid BM25+vector)

    ``token_budget=None`` resolves to ``settings.brief_token_budget``
    (default 1200, override with ``MEMEE_BRIEF_TOKEN_BUDGET``).
    """
    if token_budget is None:
        token_budget = default_token_budget()

    lines: list[str] = []
    # Briefing-wide near-duplicate collapse; every layer consults it
    # before spending budget on a bullet.
    dedupe = _TitleDeduper()

    def current_tokens() -> int:
        return _count_tokens("\n".join(lines))

    def would_fit(candidate: str, budget: int) -> bool:
        projected = _count_tokens("\n".join(lines + [candidate]))
        return projected <= budget

    # Reserve tail budget for footer (2 lines: stats + token counter).
    # Footer lines are ~50 chars each → ~25 tokens total. Round up a bit.
    FOOTER_RESERVE = 40

    # Find project context
    project = _find_project(session, project_path)
    stack_tags = _get_stack_tags(project)
    exclude_tags = _get_exclude_tags(stack_tags)

    # Relevance floor (2026-09-24 hardening): the task's own vocabulary,
    # stopwords and the closed multilingual chit-chat filler list
    # (``_CHITCHAT_FILLERS`` -- "co dál?", "ok", "thanks", "pokračuj")
    # stripped out. ``task_terms`` also feeds Layer 0.5's tag-overlap scope
    # below; ``is_chitchat`` gates Layer 1 further down. A *literally*
    # empty task (SessionStart, no prompt typed yet) is NOT chit-chat --
    # that path still falls back to the project's own stack-tagged
    # patterns, exactly as before this fix. Chit-chat is a real, non-empty
    # prompt that turned out to carry no informative token at all.
    #
    # Per-prompt path (2026-11-14): the prompt is capped to its opening
    # (``MEMEE_BRIEF_PROMPT_CHARS``) before anything routes on it, and the
    # gate -- the floor, the title/tag and body hit counts, the foreign bar --
    # counts ``gate_terms``: the prompt's own words, *not* the query
    # expansion. Expansion is recall for the search; counted as evidence it
    # turned the one-word "test" into four terms and cleared the floor.
    if per_prompt:
        task = _bt.cap_prompt(task)
    # Dates and corrections; the lines added to later prompts can go without
    # (``MEMEE_BRIEF_LINES_CURRENT=0``), e.g. while `memee eval quiet` runs.
    current = not per_prompt or select == "rule" or _lines_current()
    task_terms = _informative_terms(task)
    gate = per_prompt and _prompt_gate_enabled() and bool(task and task.strip())
    gate_terms = _bt.prompt_terms(task) if gate else task_terms
    min_terms = _layer1_min_informative_tokens()
    if gate:
        min_terms = max(min_terms, _prompt_min_terms())
    is_chitchat = bool(task and task.strip()) and (
        len(gate_terms) < min_terms
    )

    # Semantic gate (see _semantic_min): per-prompt, vectors allowed, a
    # prompt worth routing, and an embedded corpus. Off otherwise -- the
    # explicit paths (get_briefing, `memee brief --task`) never set
    # per_prompt, the hook's --fast path never sets use_vectors.
    semantic_floor = 0.0
    prompt_vec = None
    if gate and use_vectors and not is_chitchat:
        semantic_floor = _semantic_min()
        if semantic_floor > 0:
            from memee.engine.search import _db_has_any_embeddings as _has_emb

            if _has_emb(session):
                prompt_vec = _prompt_vector(task)
    semantic_on = prompt_vec is not None
    semantic_foreign_floor = _semantic_foreign_min(semantic_floor)

    # With a cross-encoder configured (engine/brief_rerank, off by default)
    # it decides instead of the cosine floor: it reads prompt and memory
    # together and separates related from unrelated better. Another
    # project's memory still has to clear the cosine foreign floor too.
    rerank_scorer = None
    rerank_min = 0.0
    if semantic_on:
        from memee.engine import brief_rerank as _brief_rerank

        rerank_scorer = _brief_rerank.make_scorer(task)
        rerank_min = _brief_rerank.min_score()

    def _semantic_ok(memory, foreign: bool = False) -> bool:
        sim = _memory_similarity(prompt_vec, memory)
        if sim is None:
            return False
        if rerank_scorer is not None:
            score = rerank_scorer(memory)
            if score is not None:
                if foreign and sim < semantic_foreign_floor:
                    return False
                return score >= rerank_min
        return sim >= (semantic_foreign_floor if foreign else semantic_floor)

    # ── Layer 0: Critical anti-patterns in scope ──
    #
    # v2.2.3 hardening: the previous header ("CRITICAL (always):") and the
    # ``⚠`` glyph mimicked Claude Code's own system-warning surfaces and
    # framed the block as instruction rather than state. Combined with
    # imperative seed-pack titles ("Never X") the rendered output read as
    # an unsigned directive — exactly the pattern v2.2.1 rewrote out of
    # the citation footer. Header is now a declarative section label,
    # bullets use a neutral glyph, and the block honours ``MEMEE_QUIET``
    # / new ``MEMEE_NO_LAYER0`` kill switches so an operator can silence
    # this surface without uninstalling Memee. Seed-pack titles were
    # rewritten in tandem so the bullet text itself is declarative.
    #
    # v2.4.19 maturity gate: ``severity=critical`` alone no longer earns
    # the always-on block. An anti-pattern still at ``hypothesis`` is one
    # agent's unverified hunch; rendering it under "Critical" — with a
    # 54%-confidence badge, as the audit's demo DB did — teaches the
    # reader to discount the whole block. Severity says how bad it would
    # be if true; maturity says whether it *is* true, and Layer 0 needs
    # both. Hypothesis anti-patterns still reach the agent through
    # Layer 1 search, where they read as candidates rather than canon.
    _LAYER0_MATURITIES = (
        MaturityLevel.TESTED.value,
        MaturityLevel.VALIDATED.value,
        MaturityLevel.CANON.value,
    )
    critical_aps = (
        [] if _layer0_suppressed()
        else (
            session.query(Memory, AntiPattern)
            .join(AntiPattern, AntiPattern.memory_id == Memory.id)
            .filter(
                AntiPattern.severity == "critical",
                Memory.maturity.in_(_LAYER0_MATURITIES),
                # v2.4.21 staging: a staged critical anti-pattern is
                # still a draft. Layer 0 is the one block that bypasses
                # every relevance check, so an un-reviewed row landing
                # here would be the loudest possible place to leak.
                _active_clause(),
                # F1: a personal / above-ceiling anti-pattern must not be
                # broadcast to every agent through the always-on block.
                *_sharing_filters(session),
            )
            .order_by(Memory.confidence_score.desc())
            # Over-fetch: the near-duplicate collapse below runs on the
            # *result set*, so a hard LIMIT 3 in SQL would let three
            # copies of one anti-pattern crowd out two real ones.
            .limit(LAYER0_MAX_BULLETS * 5)
            .all()
        )
    )

    # Variants folded under a consolidated rule never speak for themselves.
    critical_aps = [
        (m, ap) for m, ap in critical_aps
        if not out_of_circulation(m)
    ]

    # Only the rows actually rendered are de-duped out of later layers —
    # the over-fetched tail must stay eligible for Layer 1.
    layer0_ids: set[str] = set()
    if critical_aps:
        header = "Critical anti-patterns in scope:"
        if would_fit(header, token_budget - FOOTER_RESERVE):
            lines.append(header)
            layer0_start_tokens = _count_tokens("\n".join(lines))
            shown = 0
            for m, _ap in critical_aps:
                if shown >= LAYER0_MAX_BULLETS:
                    break
                if not dedupe.accept(m):
                    continue
                candidate = _bullet("•", m, current=current)
                # Layer-0 sub-cap, scaled to the budget: bullets now carry
                # body text, so the flat ~100-token cap of the title-only
                # era would allow a single bullet at any budget.
                if current_tokens() + _count_tokens("\n" + candidate) > min(
                    token_budget - FOOTER_RESERVE,
                    layer0_start_tokens + max(100, token_budget // 4),
                ):
                    break
                if not would_fit(candidate, token_budget - FOOTER_RESERVE):
                    break
                lines.append(candidate)
                layer0_ids.add(m.id)
                shown += 1
            if shown:
                lines.append("")
            else:
                # Header with nothing under it is noise — take it back.
                lines.pop()

    # ── Layer 0.5: Authoritative ("pinned") memories ──
    #
    # v2.3.1. Acts on Mem0 issue #4926 and Letta issue #3116: org
    # policies, personas, and hard constraints get out-ranked by
    # conversational similarity hits, so the agent never sees them.
    # Layer 0.5 surfaces every ``is_authoritative=True`` memory whose
    # tags overlap the task or project stack — regardless of
    # cosine/BM25 score. Bypasses Layer 1's filter chain entirely.
    #
    # Tag-overlap gate: at least one tag in common with either the task
    # tokens or the project stack. A pinned memory with NO scope signal at
    # all to compare against only renders when the row *itself* is
    # explicitly declared global (empty ``Memory.tags``) — see the 2026-
    # 09-24 fix note below the "no scope_tags" branch; the maturity gate
    # excludes DEPRECATED so a superseded policy doesn't keep firing.
    #
    # Budget: shares the global ``token_budget - FOOTER_RESERVE`` with
    # everything else. Hard sub-cap of ~120 tokens (~5 pinned bullets)
    # so a user who pins 50 policies doesn't starve the search-routed
    # block. Caller can tune via ``MEMEE_PINNED_MAX_BULLETS``.
    pinned_ids: set[str] = set()
    if not _layer05_suppressed():
        try:
            max_pinned = max(
                1, int(os.environ.get("MEMEE_PINNED_MAX_BULLETS", "5"))
            )
        except ValueError:
            max_pinned = 5

        # v2.3.3 perf fix: push tag-overlap into SQL via the
        # normalised ``memory_tags`` index instead of loading every
        # authoritative row and filtering in Python. At 10 k
        # authoritative memories the pre-v2.3.3 Python loop measured
        # ~500 ms; the SQL path serves the same set in <10 ms.
        #
        # Scope rules:
        #   • mem_tags empty (declared global policy) → always include,
        #     regardless of whether the caller has scope_tags to offer
        #   • mem_tags non-empty → require ≥1 tag in common with scope_tags
        # The query is split into "tagged" (overlap) + "global" (empty
        # tags) so we can express each branch as a single SQL.
        #
        # 2026-09-24 fix: this used to have a third branch — "no
        # scope_tags at all (no task + no project stack) → load the top-N
        # pinned by confidence, unconditionally". On a real brain that
        # showed a SCOPED policy (non-empty tags, e.g. a single-project
        # hypothesis) as the filler for every OTHER project's no-task
        # briefing, purely because it happened to be the only
        # ``is_authoritative`` row and nothing else was competing for the
        # slot. A pinned policy with a scope only fires inside that scope;
        # "no scope info available" is not the same claim as "applies
        # everywhere" — only an explicitly empty-tags row gets to make
        # that claim. Removing the branch means the overlap query below is
        # simply a no-op when ``scope_tags`` is empty (nothing to match
        # against, so nothing overlaps) and only the global branch fires.
        from memee.storage.models import MemoryTag

        scope_tags = {t.lower() for t in stack_tags} | task_terms

        matching: list[Memory] = []
        base_filter = (
            Memory.is_authoritative.is_(True),
            Memory.maturity != MaturityLevel.DEPRECATED.value,
            _active_clause(),
            brain_clause(),
            # F1: a pinned personal / confidential policy stays out of the
            # cross-agent briefing unless the brain policy opts in.
            *_sharing_filters(session),
        )

        # Overlap branch: pinned rows whose normalised tag-index contains
        # at least one scope tag. ``DISTINCT`` because a row can match on
        # multiple tags. A no-op (empty query set) when ``scope_tags`` is
        # empty — nothing to overlap against.
        overlap_rows: list[Memory] = []
        if scope_tags:
            overlap_rows = (
                session.query(Memory)
                .join(MemoryTag, MemoryTag.memory_id == Memory.id)
                .filter(
                    *base_filter,
                    MemoryTag.tag.in_(scope_tags),
                )
                .distinct()
                .order_by(Memory.confidence_score.desc())
                .limit(max_pinned)
                .all()
            )
        seen = {m.id for m in overlap_rows}
        # Global branch: pinned rows EXPLICITLY declared global —
        # ``Memory.tags`` JSON is empty/null. Critically, do NOT gate this
        # on ``not exists MemoryTag`` (the pre-v2.4.14 rule): the
        # MemoryTag index can be stale on a row whose ``Memory.tags`` JSON
        # is populated, so absence in the index silently leaks a scoped
        # pinned policy ("python") into unrelated tasks ("react") as if it
        # were a global policy. The JSON column is the source of truth —
        # the index is a cache the router rebuilds via
        # ``memee reindex-tags``. Runs unconditionally, including when
        # ``scope_tags`` is empty — that's the only case left where a row
        # with real (non-empty, non-overlapping) tags must NOT appear.
        remaining = max_pinned - len(overlap_rows)
        global_rows: list[Memory] = []
        if remaining > 0:
            global_rows = (
                session.query(Memory)
                .filter(
                    *base_filter,
                    or_(
                        Memory.tags.is_(None),
                        func.json_array_length(Memory.tags) == 0,
                    ),
                )
                .order_by(Memory.confidence_score.desc())
                .limit(remaining)
                .all()
            )
        # Concatenate, preserving confidence order via merge.
        merged = list(overlap_rows) + [
            m for m in global_rows if m.id not in seen
        ]
        merged.sort(key=lambda m: (m.confidence_score or 0.0), reverse=True)
        matching = merged[:max_pinned]

        if matching:
            header = "Pinned policies in scope:"
            if would_fit(header, token_budget - FOOTER_RESERVE):
                lines.append(header)
                pinned_start_tokens = _count_tokens("\n".join(lines))
                for m in matching:
                    if not dedupe.accept(m):
                        continue
                    candidate = _bullet("→", m, current=current)
                    # Sub-cap: ≤ ~120 tokens of pinned content (scaled
                    # with the budget since v2.4.19). Same shape as
                    # Layer 0's cap, just sized for the longer titles
                    # policies tend to have.
                    if current_tokens() + _count_tokens("\n" + candidate) > min(
                        token_budget - FOOTER_RESERVE,
                        pinned_start_tokens + max(120, token_budget // 4),
                    ):
                        break
                    if not would_fit(candidate, token_budget - FOOTER_RESERVE):
                        break
                    lines.append(candidate)
                    pinned_ids.add(m.id)
                if pinned_ids:
                    lines.append("")
                else:
                    lines.pop()  # every candidate collapsed as a near-dup

    # ── Layer 0.6: Open contexts (v2.4.20 — plan 2.2) ──
    #
    # Everything else in this briefing answers "what does the org
    # know?". This block answers "what was I in the middle of?" — the
    # unfinished work a previous session parked in the context store
    # (engine/context_store.py) because the quality gate correctly
    # refuses to let a half-done migration into the knowledge base.
    #
    # Pointers only: title, age, ``[ctx:abcd1234]``. The body is
    # deliberately withheld — a week-old handoff nobody resolved should
    # cost one line of budget, not a paragraph, and the agent that
    # cares fetches it with ``context_read`` / ``memee context show``.
    # Placed above Layer 0.7 because resuming interrupted work beats
    # re-verifying canon, and below the pinned policies because a
    # constraint outranks a to-do.
    try:
        from memee.engine.context_store import (
            age_label,
            briefing_contexts,
            ctx_token,
        )

        try:
            max_contexts = max(
                1, int(os.environ.get("MEMEE_CONTEXT_MAX_BULLETS", "3"))
            )
        except ValueError:
            max_contexts = 3

        # `briefing_contexts` (not the raw `open_contexts`) age-filters
        # (MEMEE_CONTEXT_MAX_AGE_DAYS, default 14d) and collapses a thread
        # of handoffs to its newest pointer — a stale or superseded-in-all-
        # but-status blob must not crowd out real ones. See
        # engine/context_store.py.
        blobs = briefing_contexts(
            session,
            project=project_path if project_path else None,
            project_row=project,
            limit=max_contexts,
        )
        if blobs:
            header = "Open contexts:"
            if would_fit(header, token_budget - FOOTER_RESERVE):
                lines.append(header)
                context_start_tokens = _count_tokens("\n".join(lines))
                shown_contexts = 0
                for blob in blobs:
                    title = _truncate(_clean_body(blob.title), 90)
                    age = age_label(blob.updated_at or blob.created_at)
                    # Same two-space indent as ``_bullet`` so the compact
                    # path (cli._to_compact) trims these lines like any
                    # other bullet.
                    candidate = f"  ○ {title} — {age} {ctx_token(blob.id)}"
                    if current_tokens() + _count_tokens("\n" + candidate) > min(
                        token_budget - FOOTER_RESERVE,
                        context_start_tokens + max(60, token_budget // 8),
                    ):
                        break
                    if not would_fit(candidate, token_budget - FOOTER_RESERVE):
                        break
                    lines.append(candidate)
                    shown_contexts += 1
                if shown_contexts:
                    lines.append("")
                else:
                    lines.pop()  # header with nothing under it is noise
    except Exception:
        # Best-effort, exactly like Layer 0.7: a partial schema
        # (mid-migration, pre-2.2 DB) must not cost the agent its
        # briefing.
        pass

    # ── Layer 0.65: staging backlog (one line, session start only) ──
    #
    # Staged rows are withheld from every read surface by design, so a pen
    # nobody reviews is invisible — 398 lessons sat there for a month. One
    # line at SessionStart (no task yet; never on a per-prompt briefing)
    # keeps the backlog from being forgotten. The nightly `memee stage auto`
    # normally drains it; this line is the fallback when it does not.
    if not (task and task.strip()):
        try:
            from memee.engine.stage_auto import staged_backlog

            pending = staged_backlog(session)["count"]
            if pending:
                note = (
                    f"  ◇ {pending} lesson{'' if pending == 1 else 's'} "
                    "waiting in staging — memee stage list"
                )
                if would_fit(note, token_budget - FOOTER_RESERVE):
                    lines.append(note)
                    lines.append("")
        except Exception:
            pass

    from memee.engine import brief_pick
    from memee.engine.search import _db_has_any_embeddings

    selecting = "off"
    if (task or "").strip() and (select or not per_prompt):
        selecting = brief_pick.mode(select)
    # A task the memory holds nothing about gets an empty briefing: the search
    # always finds the nearest notes, however far they are.
    task_floor = brief_pick.min_similarity() if (
        selecting != "off" and use_vectors and _db_has_any_embeddings(session)) else 0.0
    task_vec = _prompt_vector(task) if task_floor > 0 else None

    def fits_task(m) -> bool:
        if task_vec is None:
            return True
        near = _memory_similarity(task_vec, m)
        # Names and error codes carry little meaning: two words of the task in
        # the title do as well, one for a note without a vector.
        return (near or 0) >= task_floor or \
            _title_hits(task, m) >= (1 if near is None else 2)

    # ── Layer 0.8: Conscience — planned here, rendered below ──
    #
    # Every other layer answers "what does the org know?". This one
    # answers the narrower, more urgent question the moment before the
    # agent acts: *has this exact thing gone wrong here before?* The
    # briefing runs on Claude Code's ``UserPromptSubmit`` hook, so
    # ``task`` is the user's prompt verbatim.
    #
    # Planning runs *before* Layer 0.7 and rendering *after* it, on
    # purpose. The rows a conscience bullet speaks for are exactly the
    # rows the canon re-check would otherwise offer as "? verify this" —
    # and "you tried this and it failed 4×" strictly dominates that. The
    # claimed ids are reserved here so Layer 0.7 skips them, the same
    # de-dup contract Layers 0 / 0.5 already have with 0.7 (v2.4.6).
    conscience_plan: list[dict] = []
    conscience_claimed: set[str] = set()
    if not _conscience_suppressed():
        try:
            conscience_plan = _conscience_candidates(
                session, task, layer0_ids | pinned_ids
            )
            if semantic_on:
                # Conscience entries are matched on the prompt's words too;
                # the same semantic floor applies to the memory they name.
                conscience_plan = [
                    e for e in conscience_plan if _semantic_ok(e["memory"])
                ]
            conscience_plan = [e for e in conscience_plan if fits_task(e["memory"])]
            for entry in conscience_plan:
                conscience_claimed |= entry["claim"]
        except Exception:
            # Best-effort, exactly like Layers 0.6 / 0.7: a partial schema
            # (a pre-``has_conflict`` DB, a mid-migration bind) must never
            # cost the agent its briefing.
            conscience_plan = []
            conscience_claimed = set()

    # ── Layer 0.7: Re-checking canon (v2.4.1 — Tier 1.6) ──
    #
    # The cognitive-science dossier (docs/memee-2026-roadmap.md
    # Tier 1.6) flagged: canon as currently implemented is
    # *unfalsifiable*. A pattern that hit canon two years ago and is
    # silently stale only ever deprecates if somebody manually
    # invalidates it — survivorship bias. Spaced-repetition
    # literature (Wozniak SM-2, FSRS / Ye et al. KDD 2022) solved
    # the analogous problem for human memory: actively schedule
    # re-tests of items with uncertain stability and let the test
    # outcome update the model.
    #
    # The Beta-Binomial posterior (v2.4.0) gives us the right signal
    # for free — wide HDI on a canon claim means "we say it's solid
    # but we have surprisingly little evidence for that". Combined
    # with staleness (last_applied_at age), this picks the top N
    # canon memories most in need of re-validation and surfaces them
    # under a declarative "Re-checking canon:" header.
    #
    # Feedback closes naturally: agent applying the candidate (via
    # `MemoryUsage` / `SearchEvent.accepted_memory_id`) already
    # routes to ``update_confidence`` which bumps α; explicit
    # invalidate routes to β. Skipping the candidate leaves the
    # row's score unchanged so the next select_verify_candidates
    # picks it up again — eventually surfacing the staleness to the
    # operator if nothing happens.
    verify_ids: set[str] = set()
    try:
        from memee.engine.repetition import (
            select_verify_candidates,
            verify_limit_from_env,
        )

        verify_rows = select_verify_candidates(
            session, limit=verify_limit_from_env()
        )
        # De-dup against earlier layers (v2.4.6 fix):
        #   * Layer 0 critical anti-patterns — surfaced under the
        #     "⚠"/"•" glyph already; re-surfacing them as "? verify
        #     this" was the most visible duplication bug a real
        #     install demonstrated.
        #   * Layer 0.5 pinned policies — same logic, different glyph.
        #   * Layer 0.8 conscience claims — a row the conscience is
        #     about to describe as failing (or as half of an unresolved
        #     contradiction) must not also appear as a routine re-check.
        verify_rows = [
            m for m in verify_rows
            if m.id not in pinned_ids
            and m.id not in layer0_ids
            and m.id not in conscience_claimed
        ]
        # F1: the verify candidates are built by ``engine.repetition`` (not a
        # realm-aware surface), so gate them here — a personal / above-ceiling
        # canon row must not surface in the cross-agent briefing.
        from memee.engine.realm_filter import memory_shareable

        verify_rows = [
            m for m in verify_rows
            if memory_shareable(m, scope="all-agents")
        ]

        if verify_rows:
            header = "Re-checking canon:"
            if would_fit(header, token_budget - FOOTER_RESERVE):
                lines.append(header)
                verify_start_tokens = _count_tokens("\n".join(lines))
                for m in verify_rows:
                    if not dedupe.accept(m):
                        continue
                    candidate = _bullet("?", m, current=current)
                    if current_tokens() + _count_tokens("\n" + candidate) > min(
                        token_budget - FOOTER_RESERVE,
                        verify_start_tokens + max(120, token_budget // 4),
                    ):
                        break
                    if not would_fit(candidate, token_budget - FOOTER_RESERVE):
                        break
                    lines.append(candidate)
                    verify_ids.add(m.id)
                if verify_ids:
                    lines.append("")
                else:
                    lines.pop()  # every candidate collapsed as a near-dup
    except Exception:
        # Best-effort: a broken verify pass never breaks the briefing.
        # The Beta-Binomial posterior or the staleness query could
        # fail on partial schema (mid-migration); fall through to
        # Layer 1 with no Layer 0.7 block.
        verify_ids = set()

    # ── Layer 0.8: Conscience — render (plan built above) ──
    #
    # Budget-aware in the same shape as Layers 0 / 0.5 / 0.7: a scaled
    # slice of the budget, so a brain in a bad state cannot starve the
    # search-routed block, and every candidate re-checks ``would_fit``
    # against the global budget minus the footer reserve.
    conscience_ids: set[str] = set()
    if conscience_plan:
        header = "Known failures for this task:"
        if would_fit(header, token_budget - FOOTER_RESERVE):
            lines.append(header)
            conscience_start_tokens = _count_tokens("\n".join(lines))
            shown_conscience = 0
            for entry in conscience_plan:
                if shown_conscience >= CONSCIENCE_MAX_BULLETS:
                    break
                memory = entry["memory"]
                if not dedupe.accept(memory):
                    continue
                candidate = f"  ⚠ {entry['text']}"
                if current_tokens() + _count_tokens("\n" + candidate) > min(
                    token_budget - FOOTER_RESERVE,
                    conscience_start_tokens + max(90, token_budget // 6),
                ):
                    break
                if not would_fit(candidate, token_budget - FOOTER_RESERVE):
                    break
                lines.append(candidate)
                conscience_ids |= entry["claim"]
                shown_conscience += 1
            if shown_conscience:
                lines.append("")
            else:
                lines.pop()  # header with nothing under it is noise

    # ── Layer 1: Search-routed briefing ──
    # R10 accuracy fix: ``_build_search_query`` expands the task with related
    # tokens to broaden recall — sized for vector retrieval. On BM25-only DBs
    # the expansion *dilutes* the signal (measured ΔnDCG@10 = -0.0265 on the
    # 55-query harness, p=0.035). When no embedded memories exist, skip the
    # expansion and search the raw task instead. Vector-aware DBs keep the
    # expansion, where the semantic retriever covers the recall gap.
    from memee.engine.search import search_memories

    has_vectors = use_vectors and _db_has_any_embeddings(session)
    # On vector-aware DBs we may still call expansion, but only after the
    # R14 maturity gate has had a chance to short-circuit. Passing the
    # session lets ``_build_search_query`` run the cheap canon probe.
    #
    # ``is_chitchat`` (computed above, near ``task_terms``): a real,
    # non-empty prompt that carries no informative token forces the query
    # empty here — Layer 1 does not fall back to the project's stack tags
    # the way a *literally* empty task does. Silence is the correct
    # output for "co dál?" / "ok" / "pokračuj"; searching the stack
    # instead would still be routing on a prompt that asked for nothing.
    search_query = (
        ""
        if is_chitchat
        else (
            _build_search_query(task, stack_tags, session=session)
            if has_vectors
            else (task or (" ".join(list(stack_tags)[:4]) if stack_tags else ""))
        )
    )

    if selecting != "off" and project is not None:
        search_query = brief_pick.without_name(search_query, project.name)

    if search_query:
        # Use our existing hybrid search (BM25 + vector + tags)
        # Search with task as primary query, stack tags as boost
        results = search_memories(
            session, search_query,
            tags=list(stack_tags) if stack_tags else None,
            # Other projects' notes are dropped below, after the search, so a
            # selection needs a deeper pool to have enough of its own left.
            limit=10 if selecting == "off" else brief_pick.SEARCH_LIMIT,
            use_vectors=has_vectors,
            # F1: the briefing is cross-agent — cap Layer 1 at ``internal``.
            # Personal is already withheld by ``search_memories``' default.
            max_sensitivity="internal",
        )

        # Filter: exclude unrelated TECH stacks (not business/marketing content)
        # v2.4.19: keyed on the rows Layer 0 actually *rendered*, not on
        # its over-fetched candidate set — a critical AP that lost its
        # Layer 0 slot to the near-dup collapse or the maturity gate is
        # still legitimate Layer 1 material.
        shown_ids = set(layer0_ids)
        # v2.3.1: also de-dup Layer 0.5 pinned memories so the same
        # policy doesn't appear twice when search would also surface it.
        shown_ids |= pinned_ids
        # v2.4.1: also de-dup Layer 0.7 verify candidates so the same
        # canon row doesn't appear twice when search would also surface
        # it (verify block already named it; search hit is redundant).
        shown_ids |= verify_ids
        # Layer 0.8: a row already named as a failing lesson or as half
        # of a contradiction must not come back as a plain search hit --
        # the conscience line carries strictly more information.
        shown_ids |= conscience_ids
        tech_exclude = exclude_tags or set()
        # Vocabulary the briefing is *about*: the project's stack tags plus
        # the task's (expanded) terms — the same two inputs the tech-exclude
        # filter and Layer 0.5's scope gate already draw on.
        home_vocab = {t.lower() for t in stack_tags} | task_terms
        # The foreign test asks "is this memory the home project's own?" --
        # only the project's stack says that. A task term equal to a tag
        # ("brand" in the prompt, ``brand`` on Contoso's memory) used to
        # cancel the foreign verdict outright.
        stack_vocab = {t.lower() for t in stack_tags}
        current_project_id = project.id if project is not None else None
        has_home = bool(project_path)
        other_names = (
            _other_project_names(session, project, project_path)
            if gate and has_home else set()
        )
        foreign_min = _foreign_min_terms()
        filtered = []
        from memee.engine.scope import SCOPE_CROSS, scope_label

        for r in results:
            m = r["memory"]
            if m.id in shown_ids:
                continue
            if gate:
                head_hits, body_hits = _match_profile(m, gate_terms)
                foreign = has_home and _is_foreign_memory(
                    m, current_project_id, other_names, stack_vocab
                )
                # Semantic floor: a second condition on top of the lexical
                # one below, never a way around it (vector recall alone let
                # through hub memories at cosine 0.6+, see _semantic_min).
                if semantic_on and not _semantic_ok(m, foreign=foreign):
                    continue
                if foreign:
                    # Another project's memory: markedly higher bar.
                    if len(head_hits) < foreign_min:
                        continue
                elif not head_hits and len(body_hits) < 2:
                    # Own/global memory: a title/tag hit, or two independent
                    # standalone body terms. One word inside an identifier
                    # or a long body is not routing.
                    continue
            if m.maturity == MaturityLevel.DEPRECATED.value:
                continue
            mem_tags = set(m.tags or [])
            # Other projects' hypotheses stay home. Skip a row that is
            #   (a) linked to ≥1 project,
            #   (b) NOT linked to the project being briefed,
            #   (c) still below ``validated`` (hypothesis / tested), and
            #   (d) shares no tag with the task/stack vocabulary.
            # Validated / canon rows keep propagating — knowledge matures,
            # then spreads; that is the product. Rows linked to no project
            # at all are untouched (legacy behaviour), and so is a briefing
            # with no project of its own (no home to stay in). Anti-patterns
            # go through this same list, so the Layer 1 ``warnings`` below
            # obey it too; Layer 0's critical block is global by design and
            # never reaches here.
            # ``has_home`` is "a project path was given", not "that project is
            # registered": the Memee repo itself was never registered, so
            # ``current_project_id`` was None and the rule stood down —
            # exactly the briefing the SilentUboat rows leaked into.
            # A memory session-learning labelled as one project's (scope is
            # marked at intake) stays home at ANY maturity (2026-11-20). The
            # personal ladder can make a single-project memory ``validated``
            # on session breadth; that establishes it for its project, it
            # does not make it cross-project knowledge. Unlabelled rows keep
            # the rule above: validated / canon propagate.
            if has_home and m.projects:
                linked = {pm.project_id for pm in m.projects}
                if current_project_id not in linked:
                    from memee.engine.scope import SCOPE_PROJECT

                    if (
                        (
                            m.maturity in _STAY_HOME_MATURITIES
                            or scope_label(m) == SCOPE_PROJECT
                        )
                        and not ({str(t).lower() for t in mem_tags} & home_vocab)
                    ):
                        continue
            # A memory labelled project-scoped with no project link has no
            # home the router can check; per prompt it is shown only where a
            # tag ties it to this project (it stays searchable).
            # A colleague's note about a project this computer does not know
            # stays out of explicit briefings too.
            elif (per_prompt or m.scope == "team") and has_home and not m.projects:
                from memee.engine.scope import SCOPE_PROJECT

                if scope_label(m) == SCOPE_PROJECT and not (
                    {str(t).lower() for t in mem_tags} & home_vocab
                ):
                    continue
            # A consolidated import blob ("Contoso Brand — synthesis of 107
            # conversations… Recurring themes: brand (×14)…") or a decomposed
            # index parent is a navigation node, not knowledge: its word-bag
            # matches almost any BM25 query, and nobody can act on it as a
            # bullet. Skip it — its atomic children (engine.decompose) are
            # found by the same search on their own merits.
            if mem_tags & _NAVIGATION_TAGS:
                continue
            # A variant folded under a consolidated rule
            # (engine.consolidate): the rule speaks for it in a briefing;
            # the variant stays searchable.
            # The same goes for a decision a newer one replaced.
            if out_of_circulation(m):
                continue
            # Only exclude if memory is PURELY tech from wrong stack
            # Don't exclude business/marketing/product content
            is_pure_tech = mem_tags and mem_tags.issubset(
                tech_exclude | {"testing", "ci", "devops", "deployment"}
            )
            if tech_exclude and mem_tags & tech_exclude and is_pure_tech:
                continue
            if selecting != "off" and m.type not in _LAYER1_KNOWLEDGE_TYPES:
                if m.type == MemoryType.ANTI_PATTERN.value:
                    if not m.anti_pattern:
                        continue
                # Lessons and observations: this project's own only, and general
                # ones a colleague chose to share (memee.team).
                elif m.scope == "team" and scope_label(m) == SCOPE_CROSS:
                    pass
                # With the floor below also your own that belong to no project.
                elif task_vec is not None and not m.projects and not _one_projects(m):
                    pass
                elif current_project_id not in {pm.project_id for pm in m.projects}:
                    continue
            if not fits_task(m):
                continue
            filtered.append(r)

        if selecting != "off":
            distinct = _TitleDeduper()
            filtered = brief_pick.choose(
                [r for r in filtered if distinct.accept(r["memory"])],
                task=task, project=project.name if project is not None else "",
                how=selecting,
            )

        # Separate knowledge and warnings. Knowledge = patterns AND decisions:
        # a decision ("CX measurement: NPS overweights the last mile") is the
        # most briefing-shaped memory there is, yet Layer 1 rendered only
        # ``pattern`` rows since v2 — visible the day decompose turned the
        # Contoso import blob into seven decisions and the Contoso briefing
        # went blank. Lessons stay out here on purpose: a weakly matching
        # lesson floods small brains (see tests/test_conscience.py); the
        # failing ones reach the briefing through Layer 0.8 instead.
        patterns = [
            r for r in filtered
            if r["memory"].type in _LAYER1_KNOWLEDGE_TYPES
            or (selecting != "off" and r["memory"].type != MemoryType.ANTI_PATTERN.value)
        ]
        # ``shown_ids`` already dropped everything Layer 0 rendered, so a
        # ``critical`` row reaching here is one the maturity gate held
        # back (or that lost its slot). It belongs in Warnings rather
        # than nowhere — Layer 1 frames it as a search hit, not as canon.
        warnings = [r for r in filtered
                     if r["memory"].type == MemoryType.ANTI_PATTERN.value
                     and r["memory"].anti_pattern]

        # Show patterns
        if patterns:
            label = (
                f"For \"{task[:40]}\":"
                if task
                else f"For {', '.join(sorted(stack_tags)[:3])}:"
                if stack_tags
                else "Relevant:"
            )
            if would_fit(label, token_budget - FOOTER_RESERVE):
                lines.append(label)
                pattern_bullets = 0
                for r in patterns:
                    m = r["memory"]
                    if not dedupe.accept(m):
                        continue
                    # Evidence prefix carries the confidence now, so the
                    # trailing ``(conf)`` suffix is dropped to avoid showing
                    # it twice.
                    candidate = _bullet("✓", m, current=current)
                    if not would_fit(candidate, token_budget - FOOTER_RESERVE):
                        break
                    lines.append(candidate)
                    pattern_bullets += 1
                if pattern_bullets:
                    lines.append("")
                else:
                    lines.pop()

        # Show non-critical warnings
        if warnings:
            header = "Warnings:"
            if would_fit(header, token_budget - FOOTER_RESERVE):
                lines.append(header)
                warning_bullets = 0
                for r in warnings:
                    m = r["memory"]
                    if not dedupe.accept(m):
                        continue
                    sev = m.anti_pattern.severity.upper() if m.anti_pattern else "!"
                    candidate = _bullet(f"[{sev}]", m, current=current)
                    if not would_fit(candidate, token_budget - FOOTER_RESERVE):
                        break
                    lines.append(candidate)
                    warning_bullets += 1
                if warning_bullets:
                    lines.append("")
                else:
                    lines.pop()

    # ── Footer ──
    # Scope the count to the active brain + in-circulation rows — an empty brain
    # must not advertise other brains' (or staged/deprecated) totals.
    from memee.storage.brains import active_brain
    from memee.storage.models import MaturityLevel as _Maturity
    from memee.storage.staging import active_clause

    total = (
        active_brain(
            session.query(func.count(Memory.id)).filter(
                active_clause(),
                # active_clause() gates on status (staging), not maturity — a
                # deprecated row is still status=active, so exclude it here or
                # the footer over-counts retired knowledge (its docstring above
                # promises staged AND deprecated are left out).
                Memory.maturity != _Maturity.DEPRECATED.value,
            )
        )
        .scalar()
        or 0
    )
    lines.append(f"[{total} memories — memee search <query> for more]")
    # Report the actual rendered token count rather than a flat-per-line guess.
    rendered = "\n".join(lines)
    tokens_used = _count_tokens(rendered) + _count_tokens(
        f"[~{token_budget} tokens / {token_budget} budget]"
    )
    lines.append(f"[~{tokens_used} tokens / {token_budget} budget]")

    return "\n".join(lines)


def _find_project(session: Session, project_path: str | None) -> Project | None:
    """Find project by path (with resolve fallback for tests)."""
    if not project_path:
        return None
    abs_path = str(Path(project_path).resolve())
    from memee.storage.projects import project_at

    project = project_at(session, abs_path)
    if not project:
        project = session.query(Project).filter_by(path=project_path).first()
    return project


def _get_stack_tags(project: Project | None) -> set[str]:
    """Extract lowercase tags from project stack + tags."""
    if not project:
        return set()
    tags = set()
    for s in (project.stack or []):
        tags.add(s.lower())
    for t in (project.tags or []):
        tags.add(t.lower())
    return tags


def _get_exclude_tags(stack_tags: set[str]) -> set[str]:
    """Get tags that are unrelated to current stack."""
    exclude = set()
    for tag in stack_tags:
        exclude.update(_UNRELATED_TAGS.get(tag, set()))
    exclude -= stack_tags
    return exclude


def _strong_canon_match(
    session: Session,
    raw_query: str,
    threshold: float | None = None,
) -> bool:
    """R14 maturity gate: True iff the raw query already lights up a strong
    CANON/VALIDATED ``pattern`` via BM25.

    Probe: a single FTS5 ``MATCH`` joined to ``memories`` with the type +
    maturity filter pushed into SQL, returning the top 3 ranks. We then
    normalise the top hit's BM25 rank (FTS5 returns negative scores; the
    most negative = best) against the running probe's max-magnitude and
    test against ``threshold``.

    Why one query, not the full hybrid path:

      * The expansion gate fires *before* search runs; we don't want to
        pay the vector model load (slow cold-start) just to decide
        whether to expand.
      * The probe is a single SELECT with a tight LIMIT 3. Warm cost is
        sub-millisecond on the 255-row eval corpus and ≤2 ms on the
        500-memory production tier.
      * False-negatives (gate says "no canon, expand") cost only the
        existing baseline; false-positives (gate says "skip expansion"
        when the answer needed expansion) cost recall. The high default
        threshold (0.7) biases toward the safer false-negative.

    Returns False on any error so the caller falls through to the
    existing expansion path — never block the agent on a probe failure.
    """
    if not raw_query or not raw_query.strip():
        return False
    if threshold is None:
        threshold = MATURITY_GATE_THRESHOLD

    # Defer the import to avoid a cycle at module load (search.py imports
    # router-adjacent names elsewhere). Cheap on the warm path.
    from memee.engine.search import _sanitize_fts_query

    fts_and = _sanitize_fts_query(raw_query, operator="AND")
    if not fts_and:
        return False

    brain_frag, brain_params = brain_sql(alias="m")
    # F1: the canon probe drives Layer 1's expansion decision, a cross-agent
    # surface — restrict it to the shared realms so a personal row can't gate
    # the briefing. Sensitivity on this path is enforced by the ORM hydration
    # that follows in ``search_memories``.
    from memee.engine.realm_filter import sharing_sql

    realm_frag, realm_params = sharing_sql(session, alias="m", scope="all-agents")
    sql = text(
        f"""
        SELECT f.rank
        FROM memories_fts f
        JOIN memories m ON m.rowid = f.rowid
        WHERE memories_fts MATCH :query
          AND m.type = 'pattern'
          AND m.maturity IN ('canon', 'validated')
          AND COALESCE(m.status, 'active') <> 'staged'
          AND {brain_frag}
          AND {realm_frag}
        ORDER BY f.rank
        LIMIT 3
        """
    )
    try:
        rows = session.execute(
            sql, {"query": fts_and, **brain_params, **realm_params}
        ).fetchall()
    except Exception:
        # FTS5 syntax / OperationalError / DB-level failure. Falling
        # through preserves the existing behaviour exactly — the gate
        # is purely additive when it works and a no-op when it doesn't.
        return False
    if not rows:
        return False

    # FTS5 ``rank`` is an unbounded negative score (more negative = better).
    # An absolute magnitude threshold won't generalise across corpora; what
    # we want is "the top hit dominates". Normalise the dominance ratio
    #
    #     dominance = |top| / (|top| + |second|)
    #
    # which is bounded in (0, 1]: at 1.0 the second hit is a non-match and
    # the top is unambiguous; at 0.5 top and second are tied and the
    # canon answer isn't clearly the right one. Threshold 0.7 means the
    # top is at least ~2.3× the second hit — a strong-canon signal.
    #
    # If only one row came back, treat as full dominance (top with no rival
    # is the strongest possible signal). Empty result handled above.
    ranks = [abs(r[0]) for r in rows if r[0] is not None]
    if not ranks:
        return False
    top = ranks[0]
    if len(ranks) == 1:
        return True  # single canon match, no rival
    second = ranks[1]
    denom = top + second
    if denom <= 0.0:
        return False
    dominance = top / denom
    return dominance >= threshold


def _build_search_query(
    task: str,
    stack_tags: set[str],
    session: Session | None = None,
) -> str:
    """Build search query from task description with expansion.

    Expands task with related terms to catch more relevant memories.
    "CI/CD pipeline" → "CI/CD pipeline pre-commit hooks Docker deploy"

    R14: optional maturity gate. When the gate is enabled and a session
    is available, run the cheap canon probe first; if the raw query
    already matches a CANON/VALIDATED pattern strongly, return the raw
    task and skip expansion. The expansion broadens recall at the cost
    of precision; when the canon answer is already the top BM25 hit,
    broadening only dilutes it.
    """
    if task:
        if session is not None and _maturity_gate_enabled():
            if _strong_canon_match(session, task):
                return task
        expanded = _expand_query(task)
        return expanded
    if stack_tags:
        return " ".join(list(stack_tags)[:4])
    return ""


# Query expansion: common task descriptions → add related search terms
_EXPANSIONS = {
    # ── Engineering ──
    "ci": ["pre-commit", "hooks", "lint", "pipeline", "github actions"],
    "cd": ["deploy", "release", "rollback", "docker"],
    "pipeline": ["ci", "deploy", "docker", "github actions"],
    "test": ["pytest", "mock", "fixture", "coverage", "assert"],
    "deploy": ["docker", "kubernetes", "health check", "graceful shutdown", "rollback"],
    "security": ["auth", "secret", "key", "injection", "xss", "eval", "validate"],
    "audit": ["security", "vulnerability", "compliance", "secret"],
    "performance": ["slow", "optimize", "cache", "pool", "index", "async", "latency"],
    "slow": ["performance", "optimize", "index", "pool", "N+1", "cache"],
    "database": ["query", "index", "pool", "migration", "orm", "N+1", "sql"],
    "api": ["endpoint", "timeout", "retry", "validation", "pydantic", "rest"],
    "memory leak": ["cleanup", "useEffect", "async", "gc", "close", "dispose"],
    "leak": ["memory", "cleanup", "close", "resource", "gc"],
    "migrate": ["migration", "schema", "database", "upgrade", "rollback"],
    "refactor": ["clean", "architecture", "pattern", "structure"],
    "bug": ["debug", "fix", "error", "exception", "log"],
    "monitor": ["logging", "health", "alert", "metrics", "observability"],

    # ── Marketing & Content ──
    "seo": ["meta", "title tag", "keyword", "sitemap", "canonical", "schema markup",
            "search ranking", "organic", "backlink", "content optimization"],
    "marketing": ["campaign", "landing page", "conversion", "funnel", "lead",
                  "brand", "audience", "messaging", "copy", "CTA"],
    "content": ["blog", "article", "headline", "copy", "tone", "readability",
                "engagement", "seo", "keyword", "editorial"],
    "copy": ["headline", "CTA", "value proposition", "benefit", "tone of voice",
             "persuasion", "clarity", "conversion"],
    "landing": ["conversion rate", "CTA", "above fold", "hero", "social proof",
                "testimonial", "form", "A/B test"],
    "email": ["subject line", "open rate", "click rate", "unsubscribe",
              "personalization", "drip", "sequence", "CAN-SPAM"],
    "social": ["post", "engagement", "hashtag", "schedule", "platform",
               "audience", "analytics", "viral"],
    "ads": ["CPC", "CPM", "ROAS", "targeting", "creative", "audience",
            "budget", "bidding", "retargeting"],
    "brand": ["identity", "guideline", "tone", "voice", "positioning",
              "logo", "color", "typography", "consistency"],

    # ── Product ──
    "product": ["roadmap", "feature", "user story", "requirement", "prioritize",
                "stakeholder", "MVP", "iteration", "feedback"],
    "roadmap": ["priority", "quarter", "milestone", "epic", "deadline",
                "resource", "dependency", "scope"],
    "feature": ["requirement", "user story", "acceptance criteria", "scope",
                "edge case", "rollout", "flag"],
    "user research": ["interview", "survey", "persona", "journey", "pain point",
                      "usability", "prototype", "feedback"],
    "pricing": ["tier", "freemium", "conversion", "churn", "LTV", "ARPU",
                "willingness to pay", "competitor"],
    "metrics": ["KPI", "OKR", "north star", "funnel", "retention", "activation",
                "engagement", "churn", "DAU", "MAU"],
    "launch": ["go-to-market", "announcement", "beta", "waitlist", "Product Hunt",
               "press", "demo", "onboarding"],
    "mvp": ["scope", "minimal", "validate", "hypothesis", "iteration", "lean"],
    "feedback": ["NPS", "survey", "interview", "review", "support ticket",
                 "churn reason", "feature request"],
    "onboarding": ["activation", "first value", "tutorial", "checklist",
                   "time to value", "drop-off", "retention"],

    # ── Design & UX ──
    "design": ["UI", "UX", "wireframe", "mockup", "prototype", "component",
               "layout", "spacing", "typography", "color"],
    "ux": ["usability", "flow", "journey", "friction", "accessibility",
           "navigation", "information architecture", "heuristic"],
    "ui": ["component", "design system", "responsive", "mobile", "dark mode",
           "animation", "icon", "button", "form"],
    "accessibility": ["WCAG", "aria", "screen reader", "contrast", "keyboard",
                      "alt text", "focus", "semantic HTML"],
    "design system": ["token", "component library", "documentation", "variant",
                      "theme", "consistency", "Storybook"],

    # ── Data & Analytics ──
    "analytics": ["tracking", "event", "funnel", "cohort", "dashboard",
                  "Google Analytics", "Mixpanel", "segment"],
    "data": ["pipeline", "ETL", "warehouse", "lake", "quality", "schema",
             "transformation", "dbt", "SQL"],
    "dashboard": ["chart", "visualization", "KPI", "real-time", "filter",
                  "export", "Grafana", "Recharts"],
    "a/b test": ["experiment", "variant", "significance", "sample size",
                 "confidence", "control", "hypothesis"],
    "tracking": ["event", "property", "user ID", "session", "attribution",
                 "pixel", "consent", "GDPR"],

    # ── Operations & Legal ──
    "gdpr": ["consent", "data deletion", "right to access", "DPA",
             "data processor", "retention", "privacy policy"],
    "compliance": ["GDPR", "SOC2", "HIPAA", "audit", "policy", "retention",
                   "encryption", "access control"],
    "legal": ["terms", "privacy", "GDPR", "license", "contract",
              "intellectual property", "liability"],
    "hiring": ["job description", "interview", "assessment", "culture fit",
               "compensation", "equity", "onboarding"],
    "process": ["workflow", "automation", "documentation", "template",
                "checklist", "SOP", "retrospective"],

    # ── Law (practice, not just tech-legal) ──
    "case": ["client", "matter", "filing", "court", "precedent", "brief",
             "hearing", "evidence", "statute"],
    "contract": ["clause", "term", "liability", "indemnity", "breach",
                 "negotiation", "party", "obligation", "amendment"],
    "litigation": ["deposition", "discovery", "motion", "pleading", "court",
                   "settlement", "appeal", "plaintiff", "defendant"],

    # ── Medicine / healthcare ──
    "patient": ["diagnosis", "history", "symptom", "treatment", "referral",
                "chart", "medication", "follow-up", "consent"],
    "diagnosis": ["symptom", "differential", "test", "imaging", "lab",
                  "treatment", "prognosis", "workup"],
    "treatment": ["medication", "dose", "therapy", "protocol", "side effect",
                  "contraindication", "follow-up", "outcome"],
    "clinical": ["trial", "protocol", "endpoint", "cohort", "guideline",
                 "evidence", "outcome", "adverse event"],

    # ── Finance & accounting ──
    "tax": ["deduction", "return", "VAT", "filing", "liability", "depreciation",
            "compliance", "audit", "withholding"],
    "accounting": ["ledger", "reconciliation", "balance sheet", "invoice",
                   "accrual", "payroll", "audit", "cashflow", "GAAP"],
    "budget": ["forecast", "variance", "actuals", "allocation", "cost",
               "revenue", "cashflow", "quarter"],
    "invoice": ["payment", "due date", "reconciliation", "tax", "purchase order",
                "receivable", "terms"],

    # ── Education / academia / research ──
    "curriculum": ["syllabus", "lesson", "assessment", "objective", "module",
                   "standard", "rubric", "outcome"],
    "research": ["hypothesis", "method", "dataset", "analysis", "literature",
                 "citation", "peer review", "sample", "result"],
    "thesis": ["literature review", "methodology", "hypothesis", "citation",
               "supervisor", "defense", "chapter", "argument"],
    "grading": ["rubric", "assessment", "feedback", "criteria", "score",
                "plagiarism", "submission"],

    # ── HR / recruiting / sales / real estate ──
    "recruiting": ["candidate", "sourcing", "screening", "interview", "offer",
                   "pipeline", "ATS", "job description"],
    "sales": ["lead", "pipeline", "deal", "quota", "prospect", "proposal",
              "negotiation", "close", "CRM", "forecast"],
    "property": ["listing", "valuation", "lease", "tenant", "mortgage",
                 "closing", "appraisal", "inspection", "offer"],
}


import re as _re


def _keyword_matches(task_lower: str, keyword: str) -> bool:
    """True iff ``keyword`` occurs in ``task_lower`` at word/phrase boundaries.

    Old code used ``keyword in task_lower`` which matched substrings inside
    longer words — ``"ci"`` inside ``"pricing"`` pulled pre-commit, lint, and
    hooks into an SEO-copy task. We now anchor every expansion key to
    boundaries so ``pricing`` no longer triggers ``ci``.

    Keys can be single tokens (``"ci"``) or multi-token phrases (``"user
    research"`` / ``"a/b test"``). Both are treated as whole phrases.
    """
    if not keyword:
        return False
    # Escape the key and wrap with boundary assertions. ``\b`` anchors on
    # word-boundary transitions, which is what we want for identifier-like
    # tokens and for multi-word phrases alike. For keys containing a slash
    # (e.g. ``a/b test``) ``\b`` still does the right thing on both sides.
    pattern = r"\b" + _re.escape(keyword) + r"\b"
    return _re.search(pattern, task_lower) is not None


def _expand_query(task: str) -> str:
    """Expand a task description with related terms for broader search.

    The match rule is token/phrase boundaries, not naive substring. We also
    cap total added terms so a generic query ("pricing page copy" → pricing +
    copy + landing) doesn't drown the primary signal.
    """
    task_lower = task.lower()
    additions: list[str] = []
    seen: set[str] = set()

    # Iterate in insertion order so the most specific (multi-word) keys have
    # first shot at the budget. Callers control order via dict ordering above.
    for keyword, expansions in _EXPANSIONS.items():
        if not _keyword_matches(task_lower, keyword):
            continue
        for exp in expansions[:3]:  # top 3 expansions per matched keyword
            key = exp.lower()
            if key in seen:
                continue
            seen.add(key)
            additions.append(exp)
            if len(additions) >= 9:  # hard cap; 3 keys × 3 terms keeps queries tight
                break
        if len(additions) >= 9:
            break

    if additions:
        return task + " " + " ".join(additions)
    return task
