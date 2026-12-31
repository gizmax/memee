"""BM25: one all-terms word-bag must not starve partial-match atomic memories.

Real brain, 2026-09-10: ``brief --task "Contoso CX positioning and NPS
measurement"`` returned only the 107-conversation import blob (the one row
containing every query term, "and" included) while the atomic decisions
decomposed from it — each matching most of the terms — never appeared,
because the OR fallback fired only when AND returned nothing.
"""

from __future__ import annotations

from memee.engine.search import search_memories
from memee.storage.models import Memory


def _mem(title, content, **kw):
    return Memory(type=kw.pop("type", "pattern"), title=title, content=content,
                  tags=kw.pop("tags", ["contoso"]), confidence_score=0.6, **kw)


def test_and_hit_does_not_suppress_or_topup(session):
    bag = _mem(
        "Contoso Brand — consolidated synthesis",
        "contoso cx positioning nps measurement brand pr crisis and everything else "
        "mentioned across many conversations: chanel reebok webtop100 forbes swot",
    )
    atomic = _mem(
        "CX measurement: Contoso runs post-purchase NPS which overweights the last mile",
        "Decided to add a mid-journey pulse. Origin: Contoso Brand.",
        type="decision",
    )
    unrelated = _mem("Postgres pool per worker", "one pool per worker process, never per request",
                     tags=["db"])
    session.add_all([bag, atomic, unrelated])
    session.commit()

    res = search_memories(session, "Contoso CX positioning and NPS measurement",
                          limit=10, use_vectors=False)
    ids = [r["memory"].id for r in res]
    assert bag.id in ids
    assert atomic.id in ids, [r["memory"].title for r in res]
    assert unrelated.id not in ids


def test_and_hits_keep_their_rank_ahead_of_topup(session):
    exact = _mem("alpha beta gamma delta", "alpha beta gamma delta together")
    partial = _mem("alpha beta only here", "alpha beta and nothing else of note")
    session.add_all([exact, partial])
    session.commit()
    res = search_memories(session, "alpha beta gamma delta", limit=5, use_vectors=False)
    ids = [r["memory"].id for r in res]
    assert ids.index(exact.id) < ids.index(partial.id)
