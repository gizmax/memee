"""Tier 1 importance for the historical import: embedding-based clustering.

The frequency detector (``import_history.detect_projects``) finds a project
when its *name* recurs — "Contoso" in 50 titles. That works when the operator
capitalises their clients, but it is blind to two things: a real, recurring
topic that never names a tidy entity, and a one-off chat that happens to drop
a generic work word ("help me write this email") and so slips past the work-
vocabulary filter.

This module closes both gaps *without a generative LLM*. It reuses Memee's own
local embedding model — the same one the record/search path uses — to turn each
conversation into a vector, then groups the vectors by cosine similarity. The
insight is simple and was borne out by benchmark: **a large, recurring theme
forms a tight cluster; genuine one-off noise scatters into singletons.** So a
cluster's *size* is its importance, and the singletons are the noise — no model
has to read anything or spend a token.

Everything degrades gracefully. If the embedding model is not available
(offline, not downloaded, sentence-transformers missing) ``embed_texts``
returns empty vectors, :func:`cluster_conversations` reports itself
``available=False``, and the import falls straight back to today's frequency
detection. Clustering never sinks an import.

Deps: **numpy only** (already a hard dependency). The clustering is a small
online greedy cosine pass — no scipy, no scikit-learn, no new wheels.
"""

from __future__ import annotations

import logging
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable

from memee.engine.import_history import (
    _PROJECT_STOPLIST,
    _entity_key,
    _title_case_entities,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from memee.engine.import_history import Conversation

logger = logging.getLogger(__name__)

# How much prose per conversation we hand the embedder. Title + the opening
# turn or two is where a conversation declares what it is about; a year-long
# thread's tail rarely changes the topic and only dilutes the vector.
_MAX_CLUSTER_TEXT = 1200

# Generic words dropped when we fall back to a word-frequency label (a cluster
# with no detectable entity). Bilingual, deliberately small — the entity path
# is preferred and this only names the leftovers.
_LABEL_STOPWORDS = {
    "the", "and", "for", "with", "how", "what", "why", "when", "this", "that",
    "your", "you", "from", "about", "into", "have", "help", "make", "need",
    "jak", "co", "proc", "kdy", "kde", "pro", "nebo", "ale", "jako", "mezi",
    "chci", "mam", "jsem", "napis", "napiš", "dej", "prosim", "prosím",
    "chat", "gpt", "claude", "chatgpt", "text", "prompt",
}


@dataclass
class Cluster:
    """One embedding cluster of conversations."""

    label: str
    size: int
    conversation_ids: list[str]
    is_important: bool


@dataclass
class ClusterResult:
    """Outcome of clustering an import's conversations.

    ``available=False`` means embeddings could not be produced (model missing /
    offline). The caller must then fall back to frequency detection — the other
    fields are empty and carry no signal.
    """

    clusters: list[Cluster] = field(default_factory=list)
    noise_conversations: int = 0  # members of small/singleton clusters
    available: bool = True
    note: str = ""

    @property
    def important(self) -> list[Cluster]:
        return [c for c in self.clusters if c.is_important]

    def cluster_by_conversation(self) -> dict[str, Cluster]:
        """``conversation_id -> Cluster`` for every clustered conversation."""
        out: dict[str, Cluster] = {}
        for c in self.clusters:
            for cid in c.conversation_ids:
                out[cid] = c
        return out


def _cluster_text(conv: "Conversation") -> str:
    """The prose fed to the embedder: title + the opening turn(s)."""
    parts = [conv.title or ""]
    for t in conv.turns[:3]:
        txt = (t.text or "").strip()
        if txt:
            parts.append(txt)
    blob = "\n".join(p for p in parts if p).strip()
    return blob[:_MAX_CLUSTER_TEXT]


def cluster_conversations(
    convs: list["Conversation"],
    embedder: Callable[[list[str]], list[list[float]]] | None = None,
    *,
    sim: float | None = None,
    min_cluster: int | None = None,
) -> ClusterResult:
    """Group ``convs`` into importance clusters by embedding cosine similarity.

    ``embedder`` maps a batch of texts to a list of vectors (document mode);
    it defaults to :func:`memee.engine.embeddings.embed_texts`. When it returns
    empty vectors (model unavailable) the result is ``available=False`` and the
    caller falls back to frequency detection.

    ``sim`` (default ``MEMEE_IMPORT_CLUSTER_SIM``) is the cosine threshold to
    join an existing cluster; ``min_cluster`` (default
    ``MEMEE_IMPORT_MIN_CLUSTER``) is the size at which a cluster counts as an
    important recurring topic. Clusters are returned largest-first.
    """
    if not convs:
        return ClusterResult(available=True)

    if sim is None or min_cluster is None:
        from memee.config import settings

        if sim is None:
            sim = getattr(settings, "import_cluster_sim", 0.55)
        if min_cluster is None:
            min_cluster = getattr(settings, "import_min_cluster", 3)
    sim = float(sim)
    min_cluster = max(2, int(min_cluster))

    if embedder is None:
        from memee.engine import embeddings

        def embedder(texts: list[str]) -> list[list[float]]:
            return embeddings.embed_texts(texts, is_query=False)

    texts = [_cluster_text(c) for c in convs]
    try:
        vectors = embedder(texts)
    except Exception as exc:  # pragma: no cover - a broken embedder must not sink import
        logger.warning("Import clustering embedder failed: %s", exc)
        return ClusterResult(
            available=False, note="embedding clustering unavailable"
        )

    # Graceful degradation: no model → empty batch or every row empty.
    if not vectors or all(not v for v in vectors):
        return ClusterResult(
            available=False, note="embedding clustering unavailable"
        )

    import numpy as np

    # Keep only conversations that actually embedded; a rare per-row failure
    # leaves an empty vector — those become their own noise (unclustered).
    indexed = [
        (i, v) for i, v in enumerate(vectors)
        if i < len(convs) and v and len(v) > 0
    ]
    empty_vector_convs = len(convs) - len(indexed)
    if not indexed:
        return ClusterResult(
            available=False, note="embedding clustering unavailable"
        )

    dim = len(indexed[0][1])
    rows = np.array([v[:dim] for _, v in indexed], dtype=float)
    # L2-normalise so a dot product is a cosine (embed_texts already returns
    # unit rows, but a truncated/foreign embedder might not).
    norms = np.linalg.norm(rows, axis=1, keepdims=True)
    norms[norms == 0.0] = 1.0
    rows = rows / norms

    # Online greedy cosine clustering. Each conversation joins the most similar
    # existing centroid above ``sim``, else opens a new cluster. Centroids are
    # the running (renormalised) mean of their members.
    cent = np.zeros((0, dim), dtype=float)
    sums: list["np.ndarray"] = []
    members: list[list[int]] = []  # indices into ``indexed``

    for i in range(rows.shape[0]):
        v = rows[i]
        if cent.shape[0]:
            sims = cent @ v
            best = int(np.argmax(sims))
            if float(sims[best]) >= sim:
                members[best].append(i)
                sums[best] = sums[best] + v
                c = sums[best]
                n = float(np.linalg.norm(c))
                cent[best] = c / n if n else c
                continue
        members.append([i])
        sums.append(v.copy())
        cent = np.vstack([cent, v])

    clusters: list[Cluster] = []
    noise = empty_vector_convs
    for member_idxs in members:
        conv_objs = [convs[indexed[m][0]] for m in member_idxs]
        conv_ids = [c.id for c in conv_objs]
        size = len(conv_ids)
        important = size >= min_cluster
        if not important:
            noise += size
        clusters.append(
            Cluster(
                label=_cluster_label(conv_objs),
                size=size,
                conversation_ids=conv_ids,
                is_important=important,
            )
        )

    clusters.sort(key=lambda c: (-c.size, c.label))
    return ClusterResult(
        clusters=clusters, noise_conversations=noise, available=True
    )


def _cluster_label(conv_objs: list["Conversation"]) -> str:
    """A representative label for a cluster.

    Prefer the most frequent detected entity across the members' titles/openings
    (the client or product the cluster is about); when a cluster names no clean
    entity, fall back to its most frequent significant title words.
    """
    key_counts: Counter[str] = Counter()
    forms: dict[str, Counter[str]] = {}
    for conv in conv_objs:
        probe = _cluster_text(conv)
        seen: set[str] = set()
        for ent in _title_case_entities(probe):
            key = _entity_key(ent)
            if len(key) < 2 or key in _PROJECT_STOPLIST or key.isdigit():
                continue
            if key in seen:
                continue
            seen.add(key)
            key_counts[key] += 1
            forms.setdefault(key, Counter())[ent] += 1

    if key_counts:
        best_key, _ = key_counts.most_common(1)[0]
        return forms[best_key].most_common(1)[0][0]

    # Word-frequency fallback over titles.
    words: Counter[str] = Counter()
    for conv in conv_objs:
        for w in re.findall(r"[^\W\d_]+", (conv.title or "").lower()):
            if len(w) < 4 or w in _LABEL_STOPWORDS or w in _PROJECT_STOPLIST:
                continue
            words[w] += 1
    top = [w for w, _ in words.most_common(2)]
    return " ".join(top) if top else "topic"


def is_junk_label(label: str) -> bool:
    """True when a cluster label carries no recognisable subject.

    A cluster is kept for its *size* (recurrence = importance, domain-agnostic),
    but a cluster whose label is empty, the bare ``"topic"`` fallback, or made
    up entirely of stop-words / generic chat vocabulary names nothing a human
    would recognise — so in the no-LLM path it is dropped rather than written as
    a mystery memory. This is a general junk filter (the shared stoplists), not
    tied to any one operator or domain. When ``--llm`` is on, ``judge_cluster``
    supersedes this heuristic.
    """
    t = (label or "").strip().lower()
    if not t or t == "topic":
        return True
    toks = re.findall(r"[^\W\d_]+", t)
    if not toks:
        return True
    return all(
        len(w) < 3 or w in _LABEL_STOPWORDS or w in _PROJECT_STOPLIST
        for w in toks
    )


# ── Consolidation: a whole cluster → one memory ────────────────────────────
#
# The clustering above says *which* conversations belong together and how big
# (= how important) the topic is. Consolidation turns that verdict into a
# single memory per important cluster, instead of one episode per conversation.
# Two pure helpers live here (no DB, no LLM) so they mock cleanly:
#   * ``cluster_confidence`` — size → initial confidence (a bigger recurring
#     topic starts higher on the maturation curve).
#   * ``fold_cluster_content`` — the no-LLM structured summary of a cluster's
#     members (recurring themes + representative conversations).
# The LLM synthesis and the DB write both live in ``import_history`` (they need
# ``llm_extract`` and a session); this module stays embeddings-only.


def cluster_confidence(
    size: int,
    min_cluster: int,
    *,
    base: float = 0.4,
    ceiling: float = 0.75,
    span: int = 20,
) -> float:
    """Initial confidence for a consolidated cluster memory, scaled by size.

    A cluster that recurs many times is stronger evidence that the topic
    matters than one that barely clears the importance threshold, so a bigger
    cluster starts higher on the maturation curve — a head start, never a free
    ride to canon (that still needs cross-project, cross-model validation the
    import cannot fabricate).

    The curve is a bounded log so the first few extra members buy the most and
    a 100-member megatopic saturates rather than pinning at 1.0:
    ``base`` at exactly ``min_cluster``, rising to ``ceiling`` around
    ``min_cluster + span`` members. Values stay well inside the confidence
    range that ``confidence.py`` treats as "still maturing".
    """
    size = max(int(size), int(min_cluster))
    extra = size - int(min_cluster)
    if extra <= 0:
        return round(base, 4)
    frac = math.log1p(extra) / math.log1p(max(1, int(span)))
    conf = base + (ceiling - base) * min(1.0, frac)
    return round(max(base, min(ceiling, conf)), 4)


def seed_confidence_evidence(memory, confidence: float, evidence: int) -> None:
    """Seed a fresh memory's Beta posterior to ``confidence`` with ``evidence``
    pseudo-observations, mirroring ``confidence._backfill_alpha_beta``.

    ``α = conf·n + 1`` / ``β = (1-conf)·n + 1`` makes ``α/(α+β) == conf`` while
    recording ``n`` worth of evidence, so a big cluster is both more confident
    *and* less uncertain than a barely-important one — exactly how the engine
    encodes accumulated validations. ``validation_count`` is deliberately left
    untouched: cluster size is soft evidence, not the hard cross-project
    validations that mint ``validated``/``canon``.
    """
    conf = max(0.01, min(0.99, float(confidence)))
    n = max(0, int(evidence))
    memory.confidence_score = conf
    memory.alpha = max(1.0, conf * n + 1.0)
    memory.beta = max(1.0, (1.0 - conf) * n + 1.0)


def fold_cluster_content(
    label: str,
    members: list[tuple[str, str]],
    size: int,
    *,
    max_topics: int = 8,
    max_samples: int = 6,
    cap: int = 1600,
) -> str:
    """A no-LLM structured summary of one cluster.

    ``members`` is ``[(title, summary), …]`` for the cluster's conversations.
    The fold is deterministic: the most frequent significant title words become
    a "recurring themes" list (with counts), and a handful of representative
    titles ground it. No model reads anything — the structure *is* the value.
    """
    # Recurring themes: significant words across member titles.
    words: Counter[str] = Counter()
    for title, _summary in members:
        for w in re.findall(r"[^\W\d_]+", (title or "").lower()):
            if len(w) < 4 or w in _LABEL_STOPWORDS or w in _PROJECT_STOPLIST:
                continue
            words[w] += 1
    themes = [(w, n) for w, n in words.most_common(max_topics) if n >= 1]

    # Representative conversations: distinct, non-empty titles.
    seen: set[str] = set()
    samples: list[str] = []
    for title, _summary in members:
        t = re.sub(r"\s+", " ", (title or "").strip())
        key = t.lower()
        if not t or key in seen:
            continue
        seen.add(key)
        samples.append(t)
        if len(samples) >= max_samples:
            break

    lines: list[str] = [
        f'Consolidated topic "{label}" — recurring across {size} '
        f"conversations imported from history.",
    ]
    if themes:
        lines.append("")
        lines.append("Recurring themes:")
        for w, n in themes:
            lines.append(f"- {w}" + (f" (×{n})" if n > 1 else ""))
    if samples:
        lines.append("")
        lines.append("Representative conversations:")
        for t in samples:
            if len(t) > 140:
                t = t[:139].rsplit(" ", 1)[0] + "…"
            lines.append(f"- {t}")

    content = "\n".join(lines).strip()
    if len(content) > cap:
        content = content[: cap - 1].rsplit("\n", 1)[0] + "…"
    return content
