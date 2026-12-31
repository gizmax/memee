"""Tier 1 importance for historical import: embedding clustering.

The no-LLM path to "the important stuff". A large recurring theme forms a tight
embedding cluster; genuine one-off noise scatters into singletons — so cluster
*size* is importance. These tests drive the clustering with a **mocked
embedder** (fixed vectors, never the real Qwen model) so the whole suite is
deterministic and runs offline:

* clustering separates tight groups from scattered noise,
* importance ranking (big cluster important, singleton = noise),
* representative labels,
* graceful fallback when embeddings are unavailable (import never crashes),
* the run_import integration: clusters *complement* frequency detection,
  rescuing entity-less members of a big work topic and demoting one-off chats
  that only passed on a generic work word.
"""

from __future__ import annotations

import pytest

from memee.engine.import_cluster import (
    cluster_conversations,
)
from memee.engine.import_history import Conversation, Turn


# ── Mock embedder ─────────────────────────────────────────────────────────
#
# Keys on marker tokens ("grpa"/"grpb") anywhere in the text: same marker →
# same unit vector → same cluster. Everything else gets its own orthogonal
# one-hot dimension, so unmarked conversations are guaranteed singletons. The
# markers are lowercase junk tokens, invisible to the relevance filter and the
# project detector.

_DIM = 32


def _mock_embedder(texts: list[str]) -> list[list[float]]:
    vecs: list[list[float]] = []
    noise_slot = 2
    for t in texts:
        low = t.lower()
        v = [0.0] * _DIM
        if "grpa" in low:
            v[0] = 1.0
        elif "grpb" in low:
            v[1] = 1.0
        else:
            v[noise_slot] = 1.0
            noise_slot += 1
        vecs.append(v)
    return vecs


def _conv(cid: str, title: str, *turns: str) -> Conversation:
    return Conversation(
        id=cid,
        title=title,
        turns=[Turn(role="user", text=t) for t in turns],
    )


# ── Unit: separation + importance ranking ─────────────────────────────────


def test_clusters_separate_groups_from_noise():
    convs = [
        _conv("a1", "The Contoso campaign plan", "grpa"),
        _conv("a2", "More Contoso work", "grpa"),
        _conv("a3", "Contoso again", "grpa"),
        _conv("a4", "Contoso once more", "grpa"),
        _conv("b1", "The NTL activation", "grpb"),
        _conv("b2", "NTL rollout", "grpb"),
        _conv("b3", "NTL wrap-up", "grpb"),
        _conv("n1", "Chicken soup recipe", "yummy"),
        _conv("n2", "A joke about cats", "haha"),
        _conv("n3", "Weather tomorrow", "rain"),
    ]
    res = cluster_conversations(convs, _mock_embedder)

    assert res.available is True
    important = res.important
    # Exactly two important topics: the Contoso (4) and NTL (3) clusters.
    assert len(important) == 2
    sizes = sorted((c.size for c in important), reverse=True)
    assert sizes == [4, 3]
    # The three singletons are counted as noise, none of them important.
    assert res.noise_conversations == 3
    assert all(not c.is_important for c in res.clusters if c.size < 3)


def test_importance_ranking_and_order():
    convs = [_conv(f"a{i}", f"Topic A {i}", "grpa") for i in range(5)]
    convs += [_conv("lonely", "One-off question", "singleton")]
    res = cluster_conversations(convs, _mock_embedder)

    # Largest first.
    assert res.clusters[0].size == 5
    assert res.clusters[0].is_important is True
    # The singleton is noise, not important.
    assert res.clusters[-1].size == 1
    assert res.clusters[-1].is_important is False
    assert res.noise_conversations == 1


def test_min_cluster_threshold_is_respected():
    convs = [_conv(f"a{i}", f"Pair {i}", "grpa") for i in range(2)]
    # min_cluster=3 → a 2-member cluster is NOT important.
    res = cluster_conversations(convs, _mock_embedder, min_cluster=3)
    assert res.clusters[0].size == 2
    assert res.clusters[0].is_important is False
    # min_cluster=2 → the same cluster now counts.
    res2 = cluster_conversations(convs, _mock_embedder, min_cluster=2)
    assert res2.clusters[0].is_important is True


# ── Unit: labels ──────────────────────────────────────────────────────────


def test_label_prefers_recurring_entity():
    convs = [
        _conv("a1", "The Contoso spring campaign", "grpa"),
        _conv("a2", "A new Contoso brief", "grpa"),
        _conv("a3", "Update the Contoso deck", "grpa"),
    ]
    res = cluster_conversations(convs, _mock_embedder)
    assert "contoso" in res.clusters[0].label.lower()


def test_label_falls_back_to_title_words():
    # No mid-sentence entity in any title → word-frequency label.
    convs = [
        _conv("a1", "quarterly revenue forecast", "grpa"),
        _conv("a2", "quarterly revenue review", "grpa"),
        _conv("a3", "quarterly revenue notes", "grpa"),
    ]
    res = cluster_conversations(convs, _mock_embedder)
    label = res.clusters[0].label.lower()
    assert "revenue" in label or "quarterly" in label


# ── Unit: graceful fallback ───────────────────────────────────────────────


def test_empty_batch_reports_unavailable():
    convs = [_conv("a1", "Whatever", "hi")]
    res = cluster_conversations(convs, lambda texts: [])
    assert res.available is False
    assert res.clusters == []


def test_all_empty_vectors_reports_unavailable():
    convs = [_conv("a1", "x", "hi"), _conv("a2", "y", "yo")]
    res = cluster_conversations(convs, lambda texts: [[] for _ in texts])
    assert res.available is False


def test_broken_embedder_reports_unavailable():
    def boom(texts):
        raise RuntimeError("model exploded")

    res = cluster_conversations([_conv("a1", "x", "hi")], boom)
    assert res.available is False


def test_no_conversations_is_available_and_empty():
    res = cluster_conversations([], _mock_embedder)
    assert res.available is True
    assert res.clusters == []


def test_default_embedder_degrades_when_model_missing(monkeypatch):
    # No embedder passed → uses embeddings.embed_texts. Simulate the model
    # being unavailable (returns []): must degrade, not crash.
    from memee.engine import embeddings

    monkeypatch.setattr(embeddings, "embed_texts", lambda texts, is_query=False: [])
    res = cluster_conversations([_conv("a1", "hello world", "hi")])
    assert res.available is False


# ── Integration: run_import --cluster ─────────────────────────────────────


@pytest.fixture
def import_db(tmp_path, monkeypatch):
    db_path = tmp_path / "import.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    from memee import config

    config.settings = config.Settings(db_path=db_path)
    from memee.engine.quality_gate import _invalidate_dedup_cache

    _invalidate_dedup_cache()
    return db_path


def _install_convs(monkeypatch, convs):
    """Feed a fixed conversation list into run_import, bypassing adapters."""
    from memee.engine import import_history

    monkeypatch.setattr(
        import_history, "load_conversations", lambda source, path: list(convs)
    )


def _use_mock_embedder(monkeypatch):
    from memee.engine import embeddings

    monkeypatch.setattr(
        embeddings, "embed_texts",
        lambda texts, is_query=False: _mock_embedder(texts),
    )


def _integration_convs():
    # A big, work-anchored Contoso topic (detected as a project + work vocab).
    convs = [
        _conv(
            f"contoso-{i}",
            f"The Contoso campaign notes {i}",
            "let's plan the launch grpa",
        )
        for i in range(4)
    ]
    # RESCUE: no entity, no work vocab in its relevance text, but embeds into
    # the Contoso cluster (grpa). Frequency detection would drop it.
    convs.append(
        _conv("rescue-1", "Spring planning thoughts", "brainstorm grpa")
    )
    # DEMOTE: passes only on the generic work word "code", is a lone singleton.
    convs.append(
        _conv("demote-1", "Fix the code today", "just a personal one-off script")
    )
    # Plain noise: irrelevant and a singleton — unchanged either way.
    convs.append(_conv("noise-1", "Chicken soup recipe", "yummy dinner"))
    return convs


def test_run_import_cluster_populates_summary(import_db, monkeypatch):
    _install_convs(monkeypatch, _integration_convs())
    _use_mock_embedder(monkeypatch)

    from memee.engine.import_history import run_import

    summary = run_import("chatgpt", "ignored", cluster=True, group_by="cluster")

    assert summary.clustered is True
    # The Contoso cluster (4 seeds + 1 rescued) is the one important topic.
    assert any("contoso" in label.lower() for label in summary.cluster_topics)
    line = summary.clusters_line()
    assert "important topics (embedding clusters)" in line
    assert "one-off conversations (noise)" in line


def test_run_import_cluster_rescues_and_demotes(import_db, monkeypatch):
    _install_convs(monkeypatch, _integration_convs())
    _use_mock_embedder(monkeypatch)

    from memee.engine.import_history import run_import

    # Rescue/demote is the granular relevance refinement; consolidated mode
    # (the new --cluster default) folds by cluster instead, so exercise the
    # legacy path explicitly here.
    summary = run_import("chatgpt", "ignored", cluster=True, granular=True)

    # The entity-less "Spring planning" chat rides into the import on the
    # Contoso cluster; the lone "Fix the code" one-off is demoted to noise.
    assert summary.cluster_rescued == 1
    assert summary.cluster_demoted == 1


def test_run_import_cluster_changes_relevance_vs_baseline(import_db, monkeypatch):
    convs = _integration_convs()
    _install_convs(monkeypatch, convs)
    _use_mock_embedder(monkeypatch)

    from memee.engine.import_history import run_import

    # Both granular so the per-conversation ``relevant`` counter is comparable
    # (the default path would consolidate the detected project and zero it).
    base = run_import("chatgpt", "ignored", cluster=False, granular=True)
    clustered = run_import("chatgpt", "ignored", cluster=True, granular=True)

    # Rescue (+1) and demote (-1) net out on the relevant count, but the SET
    # differs: baseline keeps "Fix the code", clustering keeps "Spring
    # planning" instead. The counters prove the swap happened.
    assert base.clustered is False
    assert clustered.cluster_rescued == 1
    assert clustered.cluster_demoted == 1
    assert clustered.relevant == base.relevant + 1 - 1


def test_run_import_falls_back_when_embeddings_unavailable(import_db, monkeypatch):
    _install_convs(monkeypatch, _integration_convs())
    from memee.engine import embeddings

    monkeypatch.setattr(embeddings, "embed_texts", lambda texts, is_query=False: [])

    from memee.engine.import_history import run_import

    # cluster=True but the model is missing → must not crash, must note it,
    # and must produce the same relevance verdict as a plain run. Force
    # group_by=cluster so the embedding path (and its fallback) is exercised;
    # auto would pick per-project here and never touch embeddings.
    clustered = run_import("chatgpt", "ignored", cluster=True, group_by="cluster")
    assert clustered.clustered is False
    assert any("clustering unavailable" in n for n in clustered.notes)

    _install_convs(monkeypatch, _integration_convs())
    base = run_import("chatgpt", "ignored", cluster=False)
    assert clustered.relevant == base.relevant


def test_cli_import_accepts_cluster_flag(import_db, monkeypatch):
    _install_convs(monkeypatch, _integration_convs())
    _use_mock_embedder(monkeypatch)

    from click.testing import CliRunner

    from memee.cli import cli

    result = CliRunner().invoke(
        cli, ["import", "chatgpt", "somepath", "--cluster", "--group-by", "cluster"]
    )
    assert result.exit_code == 0, result.output
    assert "important topics (embedding clusters)" in result.output


# ── Smart consolidated import: cluster → ONE memory ────────────────────────


def _consolidation_convs():
    """A big Contoso topic (5), a smaller NTL topic (3), and two one-off noise
    conversations — the mock embedder groups on grpa/grpb, noise scatters."""
    convs = [
        _conv(f"not-{i}", f"brief for Contoso campaign {i}", "contoso work grpa")
        for i in range(5)
    ]
    convs += [
        _conv(f"ntl-{i}", f"rollout of NTL activation {i}", "ntl rollout grpb")
        for i in range(3)
    ]
    convs += [
        _conv("noise-1", "Chicken soup recipe today", "yummy dinner alpha"),
        _conv("noise-2", "A long joke about my cat", "haha standalone beta"),
    ]
    return convs


def _all_memories():
    from memee.storage.database import get_session, init_db
    from memee.storage.models import Memory

    session = get_session(init_db())
    return session, session.query(Memory).all()


def test_consolidation_one_memory_per_cluster(import_db, monkeypatch):
    _install_convs(monkeypatch, _consolidation_convs())
    _use_mock_embedder(monkeypatch)

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", cluster=True, group_by="cluster",
        commit=True, active=True, consolidate=False,
    )

    # Two important clusters → exactly two consolidated memories, NOT 8.
    assert summary.consolidated is True
    assert summary.consolidated_memories == 2
    assert summary.consolidated_from == 8
    assert summary.noise_dropped == 2
    assert summary.noise_kept == 0

    _session, memories = _all_memories()
    consolidated = [m for m in memories if "consolidated" in (m.tags or [])]
    assert len(consolidated) == 2
    # Titles keep the cluster label as the recognisable head.
    labels = " ".join(m.title.lower() for m in consolidated)
    assert "contoso" in labels
    assert "ntl" in labels
    # None of the raw 8 conversations landed as its own memory.
    assert not any("noise" in (m.tags or []) for m in memories)


def test_consolidation_links_project_and_confidence_scales_with_size(
    import_db, monkeypatch
):
    _install_convs(monkeypatch, _consolidation_convs())
    _use_mock_embedder(monkeypatch)

    from memee.engine.import_history import run_import

    run_import(
        "chatgpt", "ignored", cluster=True, group_by="cluster",
        commit=True, active=True, consolidate=False,
    )

    session, memories = _all_memories()
    consolidated = {
        ("contoso" if "contoso" in m.title.lower() else "ntl"): m
        for m in memories if "consolidated" in (m.tags or [])
    }
    # The bigger recurring topic (Contoso, 5) starts more confident than the
    # smaller one (NTL, 3) — size-scaled head start toward maturation.
    assert consolidated["contoso"].confidence_score > consolidated["ntl"].confidence_score
    # …but neither is minted straight to canon (no hard cross-project votes).
    assert consolidated["contoso"].confidence_score < 0.85
    assert consolidated["contoso"].validation_count in (0, None)

    # The Contoso memory is linked to the detected Contoso project.
    from memee.storage.models import Project, ProjectMemory

    contoso_proj = session.query(Project).filter_by(name="Contoso").first()
    assert contoso_proj is not None
    link = (
        session.query(ProjectMemory)
        .filter_by(project_id=contoso_proj.id, memory_id=consolidated["contoso"].id)
        .first()
    )
    assert link is not None
    # A consolidated work topic classifies professional → team-promotable.
    assert consolidated["contoso"].realm == "professional"


def test_noise_dropped_by_default_kept_with_flag(import_db, monkeypatch):
    _install_convs(monkeypatch, _consolidation_convs())
    _use_mock_embedder(monkeypatch)

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", cluster=True, group_by="cluster",
        commit=True, active=True, consolidate=False, keep_noise=True,
    )

    assert summary.noise_kept == 2
    assert summary.noise_dropped == 0

    _session, memories = _all_memories()
    noise = [m for m in memories if "noise" in (m.tags or [])]
    assert len(noise) == 2
    # Kept noise is low-confidence with a short half-life so decay ages it out.
    for m in noise:
        assert m.confidence_score < 0.3
        assert m.half_life <= 3.0


def test_granular_mode_keeps_legacy_episode_behavior(import_db, monkeypatch):
    _install_convs(monkeypatch, _consolidation_convs())
    _use_mock_embedder(monkeypatch)

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", cluster=True, granular=True,
        commit=True, active=True,
    )

    # Legacy path: no consolidation, one episode per (work) conversation.
    assert summary.consolidated is False
    assert summary.consolidated_memories == 0
    assert summary.episodes > 0

    _session, memories = _all_memories()
    assert not any("consolidated" in (m.tags or []) for m in memories)


def test_consolidate_runs_reduction_pass_spy(import_db, monkeypatch):
    _install_convs(monkeypatch, _consolidation_convs())
    _use_mock_embedder(monkeypatch)

    calls = {"n": 0}

    def _spy_dream(session, **kwargs):
        calls["n"] += 1
        return {
            "connections_created": 3,
            "semantic_duplicates_merged": 1,
            "promotions_applied": 0,
            "aging": {"archived": 0},
        }

    from memee.engine import dream

    monkeypatch.setattr(dream, "run_dream_cycle", _spy_dream)

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", cluster=True, group_by="cluster",
        commit=True, active=True, consolidate=True,
    )

    # The reduction pass reused dream (which itself chains lifecycle aging).
    assert calls["n"] == 1
    assert summary.reduction_ran is True
    assert summary.reduction_stats["connections_created"] == 3
    assert summary.reduction_stats["semantic_duplicates_merged"] == 1


def test_reduction_pass_graceful_skip_when_dream_unavailable(import_db, monkeypatch):
    _install_convs(monkeypatch, _consolidation_convs())
    _use_mock_embedder(monkeypatch)

    def _boom(session, **kwargs):
        raise RuntimeError("dream engine unavailable")

    from memee.engine import dream

    monkeypatch.setattr(dream, "run_dream_cycle", _boom)

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", cluster=True, group_by="cluster",
        commit=True, active=True, consolidate=True,
    )

    # A broken dream never sinks an already-committed import.
    assert summary.reduction_ran is False
    assert summary.consolidated_memories == 2
    assert any("reduction skipped" in n for n in summary.notes)


def test_no_consolidate_skips_reduction_pass(import_db, monkeypatch):
    _install_convs(monkeypatch, _consolidation_convs())
    _use_mock_embedder(monkeypatch)

    calls = {"n": 0}

    def _spy_dream(session, **kwargs):
        calls["n"] += 1
        return {}

    from memee.engine import dream

    monkeypatch.setattr(dream, "run_dream_cycle", _spy_dream)

    from memee.engine.import_history import run_import

    run_import(
        "chatgpt", "ignored", cluster=True, group_by="cluster",
        commit=True, active=True, consolidate=False,
    )
    assert calls["n"] == 0


def test_dry_run_shows_reduction_numbers(import_db, monkeypatch):
    _install_convs(monkeypatch, _consolidation_convs())
    _use_mock_embedder(monkeypatch)

    from memee.engine.import_history import run_import

    # Dry-run: counts populated, nothing written, reduction not run.
    summary = run_import("chatgpt", "ignored", cluster=True, group_by="cluster")

    assert summary.consolidated is True
    assert summary.consolidated_memories == 2
    assert summary.consolidated_from == 8
    line = summary.consolidation_line()
    assert "would consolidate into 2 project/topic memories" in line
    assert "from 8 conversations" in line
    assert "one-off dropped as noise" in line

    # Dry-run wrote nothing.
    _session, memories = _all_memories()
    assert memories == []


def test_llm_consolidation_single_call_per_cluster(import_db, monkeypatch):
    _install_convs(monkeypatch, _consolidation_convs())
    _use_mock_embedder(monkeypatch)

    from memee.engine import llm_extract
    from memee.engine.llm_extract import Extraction

    calls = {"n": 0}

    def _fake_extract(conv, **kwargs):
        calls["n"] += 1
        # One synthesis call per cluster; echo a decision naming the label.
        return Extraction(
            project=None,
            decisions=[f"Standardise the {conv.title} workflow"],
            facts=["Budget approved"],
            lessons=[],
        )

    monkeypatch.setattr(llm_extract, "extract", _fake_extract)

    from memee.engine.import_history import run_import

    # This test isolates the synthesis (extract) call count; disable the cluster
    # judge so the count is unambiguous and no real endpoint is touched.
    summary = run_import(
        "chatgpt", "ignored", cluster=True, use_llm=True, group_by="cluster",
        commit=True, active=True, consolidate=False, llm_judge=False,
    )

    # One LLM call per important cluster (2), NOT per conversation (8).
    assert calls["n"] == 2
    assert summary.consolidated_memories == 2

    _session, memories = _all_memories()
    consolidated = [m for m in memories if "consolidated" in (m.tags or [])]
    assert any("Standardise" in m.content for m in consolidated)
    assert any("Budget approved" in m.content for m in consolidated)


def test_cli_import_consolidation_line_and_flags(import_db, monkeypatch):
    _install_convs(monkeypatch, _consolidation_convs())
    _use_mock_embedder(monkeypatch)

    from click.testing import CliRunner

    from memee.cli import cli

    result = CliRunner().invoke(
        cli, ["import", "chatgpt", "somepath", "--cluster", "--group-by", "cluster"]
    )
    assert result.exit_code == 0, result.output
    assert "would consolidate into 2 project/topic memories" in result.output
    assert "one-off dropped as noise" in result.output


# ── Group-by-project consolidation (no embeddings) ─────────────────────────
#
# On a source without explicit projects (ChatGPT), raw embedding clusters
# mislabel themselves ("Here"/"NO"/a stray name); frequency-detected projects
# are clean. group_by="project" folds one memory per DETECTED PROJECT instead.


def _project_convs():
    """Two clean detected projects (Contoso ×4, NTL ×3), one relevant-via-vocab
    conversation with no project, one junk conversation whose only capitals are
    stoplisted (Tom / NO / Here / English), and a plain personal noise chat."""
    convs = [
        _conv(f"not-{i}", f"draft for Contoso campaign {i}", "work on the Contoso brief")
        for i in range(4)
    ]
    convs += [
        _conv(f"ntl-{i}", f"plan the NTL activation {i}", "the NTL rollout schedule")
        for i in range(3)
    ]
    convs += [
        # Relevant via work vocab (marketing/campaign), names no project.
        _conv("vocab-1", "help me write a marketing email", "just a campaign idea"),
        # Junk: the only mid-sentence capitals are stoplisted → no project.
        _conv("junk-1", "a note about Tom and NO plan", "the English text says Here"),
        # Plain personal noise.
        _conv("noise-1", "chicken soup recipe today", "yummy dinner"),
    ]
    return convs


def test_group_by_project_folds_one_memory_per_project(import_db, monkeypatch):
    # No embedder installed — project grouping must not need embeddings.
    _install_convs(monkeypatch, _project_convs())

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", group_by="project", min_project=3,
        commit=True, active=True, consolidate=False,
    )

    assert summary.consolidated is True
    assert summary.group_mode == "project"
    assert summary.clustered is False  # embeddings never touched
    # One memory per detected project (Contoso, NTL) — NOT per embedding cluster.
    assert summary.consolidated_memories == 2
    labels = " ".join(summary.consolidated_projects).lower()
    assert "contoso" in labels and "ntl" in labels

    _session, memories = _all_memories()
    consolidated = [
        m for m in memories
        if "consolidated" in (m.tags or []) and "project" in (m.tags or [])
    ]
    assert len(consolidated) == 2
    titles = " ".join(m.title.lower() for m in consolidated)
    assert "contoso" in titles and "ntl" in titles
    # A named project is work → professional realm; linked to the Project row.
    for m in consolidated:
        assert m.realm == "professional"

    from memee.storage.models import Project, ProjectMemory

    contoso = _session.query(Project).filter_by(name="Contoso").first()
    assert contoso is not None
    assert (
        _session.query(ProjectMemory).filter_by(project_id=contoso.id).first()
        is not None
    )


def test_group_by_project_confidence_scales_with_size(import_db, monkeypatch):
    _install_convs(monkeypatch, _project_convs())

    from memee.engine.import_history import run_import

    run_import(
        "chatgpt", "ignored", group_by="project", min_project=3,
        commit=True, active=True, consolidate=False,
    )

    _session, memories = _all_memories()
    by_name = {
        ("contoso" if "contoso" in m.title.lower() else "ntl"): m
        for m in memories if "consolidated" in (m.tags or [])
    }
    # Bigger project (Contoso ×4) starts more confident than NTL (×3), but neither
    # is minted to canon by import alone.
    assert by_name["contoso"].confidence_score > by_name["ntl"].confidence_score
    assert by_name["contoso"].confidence_score < 0.85
    assert by_name["contoso"].validation_count in (0, None)


def test_group_by_project_drops_projectless_noise(import_db, monkeypatch):
    _install_convs(monkeypatch, _project_convs())

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", group_by="project", min_project=3,
        commit=True, active=True, consolidate=False,
    )

    # vocab-1 (relevant, no project) + junk-1 + noise-1 are project-less → 3
    # dropped, none kept, no misc bucket written by default.
    assert summary.noise_kept == 0
    assert summary.noise_dropped == 3
    _session, memories = _all_memories()
    assert not any("misc" in (m.tags or []) for m in memories)


def test_group_by_project_keep_noise_folds_one_misc_bucket(import_db, monkeypatch):
    _install_convs(monkeypatch, _project_convs())

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", group_by="project", min_project=3,
        keep_noise=True, commit=True, active=True, consolidate=False,
    )

    # Only the work-looking, project-less RELEVANT conversation (vocab-1) is
    # kept — folded into a SINGLE misc bucket, never a per-conversation firehose.
    assert summary.noise_kept == 1
    _session, memories = _all_memories()
    misc = [m for m in memories if "misc" in (m.tags or [])]
    assert len(misc) == 1
    assert misc[0].confidence_score < 0.3
    assert misc[0].half_life <= 3.0


def test_junk_labels_never_become_projects():
    """The static stoplist keeps generic words out of detected projects:
    'Here', 'NO', 'English' recur but name nothing — domain- and person-
    neutral, no hardcoded individual."""
    from memee.engine.import_history import detect_projects

    convs = [
        _conv(f"j-{i}", f"a note about the NO plan {i}", "the English text says Here")
        for i in range(5)
    ]
    detected = {k.lower() for k in detect_projects(convs, min_project=2)}
    for junk in ("no", "here", "english"):
        assert junk not in detected


def test_user_name_filtered_dynamically_not_hardcoded():
    """The operator's own name is kept out of projects because it is derived
    from the profile, not hardcoded — so this works for any user, not one."""
    from memee.engine.import_history import detect_projects

    convs = [
        _conv(f"u-{i}", f"Notes from Ingrid on the Helios Platform {i}",
              "some body text")
        for i in range(5)
    ]
    # No name known → the recurring personal name is NOT specially filtered…
    plain = {k.lower() for k in detect_projects(convs, min_project=2)}
    assert "ingrid" in plain
    # …but once the profile says the user is Ingrid, her name drops out while
    # the real project (Helios Platform) stays.
    stop = _user_name_stopwords_for("Ingrid Bergman")
    scoped = {k.lower() for k in detect_projects(convs, min_project=2, extra_stop=stop)}
    assert "ingrid" not in scoped
    assert any("helios" in k for k in scoped)


def _user_name_stopwords_for(name: str) -> set[str]:
    """Compute the name-derived stopwords the way the env path would, without
    touching a real DB (the env var is the documented override)."""
    import os
    from memee.engine.import_history import _user_name_stopwords

    prev = os.environ.get("MEMEE_USER_NAME")
    os.environ["MEMEE_USER_NAME"] = name
    try:
        return _user_name_stopwords()
    finally:
        if prev is None:
            os.environ.pop("MEMEE_USER_NAME", None)
        else:
            os.environ["MEMEE_USER_NAME"] = prev


def test_relevance_is_cross_domain_not_marketing_only():
    """Genuine work in ANY profession survives the offline relevance gate —
    Memee is not a marketing tool. A lawyer's, doctor's, accountant's, and
    teacher's work is kept; a recipe and a joke are dropped as noise."""
    from memee.engine.import_history import is_relevant

    work = {
        "lawyer": "Draft the deposition questions for the litigation matter "
                  "before the court hearing.",
        "doctor": "The patient needs a referral; adjust the medication dose "
                  "and schedule a follow-up.",
        "accountant": "Reconcile the ledger, file the VAT return and post the "
                      "depreciation entries.",
        "teacher": "Update the syllabus and grade the thesis drafts before the "
                   "semester ends.",
    }
    for who, body in work.items():
        rel, _ = is_relevant(_conv(who, "notes", body), set())
        assert rel, f"{who}'s work was wrongly dropped as noise"

    noise = [
        "How long do I grill calamari tentacles on charcoal?",
        "Tell me a funny poem about a broken wind turbine.",
    ]
    for body in noise:
        rel, _ = is_relevant(_conv("chat", "fun", body), set())
        assert not rel


def test_entity_detection_handles_cyrillic_and_greek():
    """Frequency detection must work for cased non-Latin scripts too — a Russian,
    Ukrainian, or Greek user's recurring project names get detected, not only
    Latin-script ones. (CJK/Arabic/Hebrew have no case and rely on clustering.)"""
    from memee.engine.import_history import _title_case_entities, detect_projects

    assert "Кремль" in _title_case_entities("обсудили проект Кремль сегодня")
    assert "Ελλάδα" in _title_case_entities("το έργο Ελλάδα ξεκινά")
    assert "Київ" in _title_case_entities("працюємо над проектом Київ")

    convs = [
        _conv(f"ru-{i}", f"работа над проектом Кремль часть {i}", "тело текста")
        for i in range(4)
    ]
    detected = {k for k in detect_projects(convs, min_project=3)}
    assert "Кремль" in detected


def test_assign_projects_strongest_wins():
    """A conversation naming several detected projects lands with the strongest
    (highest frequency-detection count)."""
    from memee.engine.import_history import _assign_projects

    convs = [
        _conv("multi", "compare Contoso and NTL budgets", "both Contoso and NTL"),
        _conv("only-ntl", "the NTL plan for spring", "NTL only here"),
        _conv("vocab", "a marketing campaign email", "some campaign notes"),
        _conv("noise", "chicken soup recipe", "yummy dinner tonight"),
    ]
    by_project, no_project, not_relevant = _assign_projects(
        convs,
        {"Contoso": 5, "NTL": 3},          # Contoso is the stronger client
        {"contoso", "ntl"},
        {"contoso": "Contoso", "ntl": "NTL"},
    )
    assert "multi" in [c.id for c in by_project.get("Contoso", [])]
    assert "only-ntl" in [c.id for c in by_project.get("NTL", [])]
    assert [c.id for c in no_project] == ["vocab"]
    assert [c.id for c in not_relevant] == ["noise"]


# ── Auto mode: pick per-project or per-cluster by coverage ─────────────────


def test_auto_picks_project_when_brain_knows_projects(import_db, monkeypatch):
    # A brain that already knows the operator's real projects (a prior Claude
    # import) → the whitelist turns on and auto CONTINUES those projects
    # per-project, no embeddings needed. This is the main path and must not regress.
    _seed_projects(["Contoso", "NTL", "Sandcastle"])
    _install_convs(monkeypatch, _project_convs())
    _use_mock_embedder(monkeypatch)  # available, but the whitelist path shouldn't need it

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", cluster=True, min_project=3,
        commit=True, active=True, consolidate=False,
    )
    assert summary.match_known is True
    assert summary.group_mode == "project"
    assert summary.clustered is False
    assert summary.consolidated_memories == 2


def test_auto_prefers_cluster_on_clean_brain(import_db, monkeypatch):
    # Clean brain (no whitelist) → importance must be domain-agnostic, so auto
    # prefers embedding CLUSTERS (size = recurrence) over frequency projects
    # (which lean on work-vocab). Uses grp-marked convs so the mock embedder
    # forms a real cluster.
    convs = [
        _conv(f"c-{i}", f"draft for Contoso campaign {i}", "work on the Contoso brief grpa")
        for i in range(4)
    ]
    convs.append(_conv("lone-1", "one-off question", "standalone alpha"))
    _install_convs(monkeypatch, convs)
    _use_mock_embedder(monkeypatch)

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", cluster=True, min_project=3,
        commit=True, active=True, consolidate=False,
    )
    assert summary.match_known is False
    assert summary.group_mode == "cluster"
    assert summary.clustered is True
    assert summary.consolidated_memories >= 1


def _no_project_cluster_convs():
    """No recurring capitalised entity (frequency detection finds nothing), but
    the mock embedder groups four of them on 'grpa' into one tight cluster."""
    convs = [
        _conv(f"c-{i}", f"random topic number {i}", "some grpa thoughts about code")
        for i in range(4)
    ]
    convs.append(_conv("lone-1", "lonely note here", "standalone alpha musing"))
    return convs


def test_auto_falls_back_to_cluster_without_projects(import_db, monkeypatch):
    _install_convs(monkeypatch, _no_project_cluster_convs())
    _use_mock_embedder(monkeypatch)

    from memee.engine.import_history import run_import

    # No detected projects → coverage 0 → auto falls back to embedding clusters.
    summary = run_import(
        "chatgpt", "ignored", cluster=True,
        commit=True, active=True, consolidate=False,
    )
    assert summary.group_mode == "cluster"
    assert summary.clustered is True
    assert summary.consolidated_memories >= 1


def test_group_by_project_llm_synthesis_one_call_per_project(import_db, monkeypatch):
    _install_convs(monkeypatch, _project_convs())

    from memee.engine import llm_extract
    from memee.engine.llm_extract import Extraction

    calls = {"n": 0}

    def _fake_extract(conv, **kwargs):
        calls["n"] += 1
        return Extraction(
            project=None,
            decisions=[f"Standardise the {conv.title} workflow"],
            facts=["Budget approved"],
            lessons=[],
        )

    monkeypatch.setattr(llm_extract, "extract", _fake_extract)

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", group_by="project", min_project=3, use_llm=True,
        commit=True, active=True, consolidate=False,
    )

    # One synthesis call per detected project (2), NOT per conversation (7).
    assert calls["n"] == 2
    assert summary.consolidated_memories == 2
    _session, memories = _all_memories()
    consolidated = [m for m in memories if "consolidated" in (m.tags or [])]
    assert any("Standardise" in m.content for m in consolidated)
    assert any("Budget approved" in m.content for m in consolidated)


def test_cli_group_by_project_flag(import_db, monkeypatch):
    _install_convs(monkeypatch, _project_convs())

    from click.testing import CliRunner

    from memee.cli import cli

    result = CliRunner().invoke(
        cli,
        ["import", "chatgpt", "somepath", "--group-by", "project", "--min-project", "3"],
    )
    assert result.exit_code == 0, result.output
    assert "project memories" in result.output
    assert "grouping: per detected project" in result.output
    assert "Contoso" in result.output


# ── Known-project whitelist ────────────────────────────────────────────────
#
# Frequency detection cannot tell a real client (Contoso) from a recurring news
# topic (Rusko) or a game (BF6): all recur, all carry market/media vocabulary,
# so the professional-only filter waves them through. A prior Claude import has
# already seeded the brain with the operator's REAL project list; the whitelist
# restricts consolidation to that list and discards everything else.


def _seed_projects(names):
    """Put real Project rows in the brain, as a prior Claude import would."""
    from memee.engine.import_history import ensure_project
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    for n in names:
        ensure_project(session, n, tags=["seed"])
    session.commit()
    session.close()


def _known_and_unknown_convs():
    """A known project (Contoso ×3) and a 'Rusko'-style bucket (×3) that recurs
    and carries work vocab — so it passes professional-only — but names no known
    project: the exact leak the whitelist must close. Plus a plain noise chat."""
    convs = [
        _conv(f"not-{i}", f"draft for Contoso campaign {i}", "work on the Contoso brief")
        for i in range(3)
    ]
    convs += [
        _conv(
            f"rus-{i}",
            f"note on the Rusko market {i}",
            "the Rusko market and revenue trends",
        )
        for i in range(3)
    ]
    convs.append(_conv("noise-1", "chicken soup recipe today", "yummy dinner"))
    return convs


def test_known_project_names_reads_from_projects(import_db):
    _seed_projects(["Contoso Brand", "NTL", "Sandcastle"])

    from memee.engine.import_history import _known_project_names
    from memee.storage.database import get_session, init_db

    session = get_session(init_db())
    names = _known_project_names(session)
    session.close()
    assert {"Contoso Brand", "NTL", "Sandcastle"} <= names


def test_match_known_project_substring_and_exact():
    from memee.engine.import_history import _match_known_project

    known = ["Contoso Brand", "Contoso PR", "NTL", "ATL 360 kampaň", "Sandcastle"]
    # Substring / word-boundary: a bare entity maps onto its known project.
    assert _match_known_project("Contoso", known) == "Contoso Brand"
    # Exact acronym match.
    assert _match_known_project("NTL", known) == "NTL"
    # A significant token of a multi-word known name.
    assert _match_known_project("ATL", known) == "ATL 360 kampaň"
    assert _match_known_project("Sandcastle", known) == "Sandcastle"
    # Unknown entities (news topic / game) match nothing.
    assert _match_known_project("Rusko", known) is None
    assert _match_known_project("BF6", known) is None
    assert _match_known_project("Evropě", known) is None


def test_match_known_restricts_to_known_buckets(import_db, monkeypatch):
    _seed_projects(["Contoso Brand"])
    _install_convs(monkeypatch, _known_and_unknown_convs())

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", group_by="project", min_project=3,
        match_known=True, commit=True, active=True, consolidate=False,
    )

    assert summary.match_known is True
    labels = " ".join(summary.consolidated_projects)
    # Only the known project kept; the professional-but-unknown Rusko bucket is
    # discarded even though it passes professional-only.
    assert "Contoso Brand" in labels
    assert "rusko" not in labels.lower()
    # The bucket surfaces under the KNOWN name, not the bare detected entity.
    assert "Contoso Brand" in summary.consolidated_projects

    # No Project row was ever minted for the discarded Rusko entity.
    from memee.storage.models import Project

    session, _ = _all_memories()
    names = {p.name for p in session.query(Project).all()}
    assert "Contoso Brand" in names
    assert not any("rusko" in n.lower() for n in names)


def test_match_known_drops_professional_but_unknown(import_db, monkeypatch):
    _seed_projects(["Contoso Brand"])
    _install_convs(monkeypatch, _known_and_unknown_convs())

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", group_by="project", min_project=3,
        match_known=True, commit=True, active=True, consolidate=False,
    )
    # 3 Rusko (relevant via market/revenue vocab) + 1 recipe = 4 dropped.
    assert summary.noise_dropped == 4
    assert summary.consolidated_memories == 1  # Contoso only


def test_no_project_row_for_discarded_buckets(import_db, monkeypatch):
    _seed_projects(["Contoso Brand"])
    _install_convs(monkeypatch, _known_and_unknown_convs())

    from memee.engine.import_history import run_import

    run_import(
        "chatgpt", "ignored", group_by="project", min_project=3,
        match_known=True, commit=True, active=True, consolidate=False,
    )
    from memee.storage.models import Project

    session, _ = _all_memories()
    # Exactly the one seeded/known project — the whitelist minted nothing new.
    assert session.query(Project).count() == 1


def test_auto_enables_match_known_with_enough_projects(import_db, monkeypatch):
    _seed_projects(["Contoso Brand", "NTL", "Sandcastle"])  # >= 3 → auto-on
    _install_convs(monkeypatch, _known_and_unknown_convs())

    from memee.engine.import_history import run_import

    # Dry-run, no explicit --match-known: the brain's project count enables it.
    summary = run_import("chatgpt", "ignored", group_by="project", min_project=3)

    assert summary.match_known is True
    assert summary.known_projects >= 3
    assert "rusko" not in " ".join(summary.consolidated_projects).lower()


def test_auto_disables_match_known_below_threshold(import_db, monkeypatch):
    _seed_projects(["Contoso Brand"])  # only 1 known → below default 3 → off
    _install_convs(monkeypatch, _known_and_unknown_convs())

    from memee.engine.import_history import run_import

    summary = run_import("chatgpt", "ignored", group_by="project", min_project=3)

    assert summary.match_known is False
    # With the whitelist OFF, the professional Rusko bucket leaks back in as a
    # project — the very leak the whitelist exists to close.
    assert "rusko" in " ".join(summary.consolidated_projects).lower()


def test_whitelist_auto_triggers_project_consolidation(import_db, monkeypatch):
    _seed_projects(["Contoso Brand", "NTL", "Sandcastle"])
    _install_convs(monkeypatch, _known_and_unknown_convs())

    from memee.engine.import_history import run_import

    # No --group-by, no --cluster: the whitelist alone routes to per-project.
    summary = run_import("chatgpt", "ignored", min_project=3)
    assert summary.match_known is True
    assert summary.group_mode == "project"


def test_known_only_forces_whitelist_below_threshold(import_db, monkeypatch):
    _seed_projects(["Contoso Brand"])  # 1 known — auto would leave it off
    _install_convs(monkeypatch, _known_and_unknown_convs())

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", group_by="project", min_project=3,
        known_only=True, commit=True, active=True, consolidate=False,
    )
    assert summary.match_known is True
    assert "rusko" not in " ".join(summary.consolidated_projects).lower()


def test_cli_known_only_flag(import_db, monkeypatch):
    _seed_projects(["Contoso Brand"])
    _install_convs(monkeypatch, _known_and_unknown_convs())

    from click.testing import CliRunner

    from memee.cli import cli

    result = CliRunner().invoke(
        cli,
        ["import", "chatgpt", "somepath", "--group-by", "project",
         "--min-project", "3", "--known-only"],
    )
    assert result.exit_code == 0, result.output
    assert "known-project whitelist: on" in result.output
    assert "Contoso Brand" in result.output


# ── Domain-agnostic importance: LLM cluster judge + size, not work-vocab ────
#
# The frequency detector and _WORK_VOCAB over-fit one person's marketing/engineering
# registers. Importance must instead ride on RECURRENCE (cluster size, true in
# every field) and, with --llm, on a judge that reads the cluster and names it
# in human, domain-appropriate terms — so a lawyer's cases and a doctor's
# patients survive the same way a marketer's clients do.


def test_judge_cluster_parses_verdict(monkeypatch):
    from memee.engine import llm_extract

    def _fake_chat(messages, **kw):
        return (
            "Let me think… these are clearly the same matter.\n"
            '{"is_important": true, "name": "Case: Novák v. Stát", '
            '"kind": "project"}'
        )

    monkeypatch.setattr(llm_extract, "chat_completion", _fake_chat)
    v = llm_extract.judge_cluster(
        [("Novák hearing prep", "draft the motion"), ("Novák appeal", "deadline")]
    )
    assert v is not None
    assert v.is_important is True
    assert v.name == "Case: Novák v. Stát"
    assert v.kind == "project"


def test_judge_cluster_noise_marks_unimportant(monkeypatch):
    from memee.engine import llm_extract

    monkeypatch.setattr(
        llm_extract, "chat_completion",
        lambda messages, **kw: '{"is_important": false, "name": "", "kind": "noise"}',
    )
    v = llm_extract.judge_cluster([("random", ""), ("misc", "")], hint_label="misc")
    assert v is not None
    assert v.is_important is False
    assert v.kind == "noise"


def test_judge_cluster_robust_to_thinking_and_bad_shape(monkeypatch):
    from memee.engine import llm_extract

    # Thinking preamble + string booleans + missing kind → still coerced.
    monkeypatch.setattr(
        llm_extract, "chat_completion",
        lambda messages, **kw: (
            "reasoning {draft} then:\n"
            '{"is_important": "yes", "name": "Patient XY — diabetes follow-up"}'
        ),
    )
    v = llm_extract.judge_cluster([("visit 1", ""), ("visit 2", "")])
    assert v.is_important is True
    assert v.name == "Patient XY — diabetes follow-up"
    assert v.kind in ("project", "topic")


def test_judge_cluster_returns_none_on_endpoint_failure(monkeypatch):
    from memee.engine import llm_extract

    def _boom(messages, **kw):
        raise llm_extract.LLMError("endpoint down")

    monkeypatch.setattr(llm_extract, "chat_completion", _boom)
    assert llm_extract.judge_cluster([("a", ""), ("b", "")]) is None


def test_judge_cluster_returns_none_on_no_json(monkeypatch):
    from memee.engine import llm_extract

    monkeypatch.setattr(
        llm_extract, "chat_completion", lambda messages, **kw: "no json here, sorry"
    )
    assert llm_extract.judge_cluster([("a", ""), ("b", "")]) is None


def test_judge_cluster_empty_members_is_none():
    from memee.engine import llm_extract

    assert llm_extract.judge_cluster([]) is None


# ── is_junk_label: general junk filter, not tied to one operator ────────────


def test_is_junk_label_general():
    from memee.engine.import_cluster import is_junk_label

    assert is_junk_label("") is True
    assert is_junk_label("topic") is True
    assert is_junk_label("the and for") is True   # pure stopwords
    assert is_junk_label("chat gpt") is True        # generic chat vocab
    # A real subject in any field is not junk.
    assert is_junk_label("Novák") is False
    assert is_junk_label("diabetes follow-up") is False
    assert is_junk_label("revenue forecast") is False


# ── Importance = size, not work-vocab (non-marketing recurring cluster) ─────


def _legal_convs():
    """A recurring legal matter (grpa) and a recurring medical one (grpb) — no
    marketing/engineering vocabulary anywhere. Under the old work-vocab gate
    these would be discarded; under size-based importance they are kept."""
    convs = [
        _conv(f"nov-{i}", f"Novák hearing preparation {i}",
              "review the witness statement and the court filing grpa")
        for i in range(4)
    ]
    convs += [
        _conv(f"pat-{i}", f"patient diabetes follow-up {i}",
              "adjust the insulin dosage and review blood sugar grpb")
        for i in range(3)
    ]
    convs.append(_conv("lone", "one-off question", "what time is sunset standalone"))
    return convs


def test_non_marketing_recurring_clusters_are_kept(import_db, monkeypatch):
    # Clean brain, no --llm: two recurring non-marketing clusters must be kept
    # purely on size — no marketing words, yet both land as memories.
    _install_convs(monkeypatch, _legal_convs())
    _use_mock_embedder(monkeypatch)

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", cluster=True, group_by="cluster",
        commit=True, active=True, consolidate=False,
    )
    assert summary.consolidated_memories == 2
    assert summary.noise_dropped == 1  # the lone singleton

    _session, memories = _all_memories()
    consolidated = [m for m in memories if "consolidated" in (m.tags or [])]
    text = " ".join(m.title.lower() for m in consolidated)
    assert "novák" in text or "novak" in text
    assert "diabetes" in text
    # A recurring cluster with no marketing words is NOT forced personal.
    assert any(m.realm == "professional" for m in consolidated)


def test_llm_judge_names_cluster_domain_agnostically(import_db, monkeypatch):
    _install_convs(monkeypatch, _legal_convs())
    _use_mock_embedder(monkeypatch)

    from memee.engine import llm_extract
    from memee.engine.llm_extract import ClusterVerdict, Extraction

    def _fake_judge(members, **kw):
        blob = " ".join(t.lower() for t, _ in members)
        if "novák" in blob or "novak" in blob:
            return ClusterVerdict(True, "Case: Novák v. Stát", "project")
        if "diabetes" in blob:
            return ClusterVerdict(True, "Patient XY — diabetes follow-up", "topic")
        return ClusterVerdict(False, "", "noise")

    monkeypatch.setattr(llm_extract, "judge_cluster", _fake_judge)
    monkeypatch.setattr(
        llm_extract, "extract",
        lambda conv, **kw: Extraction(decisions=["Prepared the filing"]),
    )

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", cluster=True, use_llm=True, group_by="cluster",
        commit=True, active=True, consolidate=False,
    )
    assert summary.consolidated_memories == 2
    _session, memories = _all_memories()
    titles = " ".join(m.title for m in memories if "consolidated" in (m.tags or []))
    assert "Case: Novák v. Stát" in titles
    assert "Patient XY — diabetes follow-up" in titles


def test_llm_judge_drops_incoherent_cluster(import_db, monkeypatch):
    _install_convs(monkeypatch, _legal_convs())
    _use_mock_embedder(monkeypatch)

    from memee.engine import llm_extract
    from memee.engine.llm_extract import ClusterVerdict

    # The judge deems every cluster noise → all dropped, none written.
    monkeypatch.setattr(
        llm_extract, "judge_cluster",
        lambda members, **kw: ClusterVerdict(False, "", "noise"),
    )
    monkeypatch.setattr(llm_extract, "extract", lambda conv, **kw: None)

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", cluster=True, use_llm=True, group_by="cluster",
        commit=True, active=True, consolidate=False,
    )
    assert summary.consolidated_memories == 0
    _session, memories = _all_memories()
    assert not any("consolidated" in (m.tags or []) for m in memories)


def test_no_llm_drops_pure_junk_label_cluster(import_db, monkeypatch):
    # A recurring cluster whose only shared words are stopwords → junk label →
    # dropped in the no-LLM path (nothing a human could recognise).
    convs = [
        _conv(f"j-{i}", "the and for with", "please help me now grpa")
        for i in range(4)
    ]
    convs.append(_conv("real", "the Contoso brief", "campaign work grpb"))
    convs += [
        _conv(f"real2-{i}", "the Contoso deck", "campaign work grpb")
        for i in range(2)
    ]
    _install_convs(monkeypatch, convs)
    _use_mock_embedder(monkeypatch)

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", cluster=True, group_by="cluster",
        commit=True, active=True, consolidate=False,
    )
    _session, memories = _all_memories()
    titles = " ".join(m.title.lower() for m in memories if "consolidated" in (m.tags or []))
    # The Contoso cluster survives; the pure-stopword cluster is dropped as junk.
    assert "contoso" in titles
    assert "and for" not in titles


def test_work_vocab_is_hint_not_gate_for_realm(import_db, monkeypatch):
    # A personal recurring cluster (family life markers) → personal realm; a
    # neutral recurring cluster with no marketing words → professional (not
    # forced personal). Work-vocab only nudges, never gates keep/drop.
    convs = [
        _conv(f"fam-{i}", f"planning my daughter's birthday party {i}",
              "my wife and my kids want a cake grpa")
        for i in range(3)
    ]
    convs += [
        _conv(f"neu-{i}", f"restoring an old bicycle {i}",
              "the frame and the gears need cleaning grpb")
        for i in range(3)
    ]
    _install_convs(monkeypatch, convs)
    _use_mock_embedder(monkeypatch)

    from memee.engine.import_history import run_import

    summary = run_import(
        "chatgpt", "ignored", cluster=True, group_by="cluster",
        commit=True, active=True, consolidate=False,
    )
    assert summary.consolidated_memories == 2
    _session, memories = _all_memories()
    by_realm = {
        m.realm for m in memories if "consolidated" in (m.tags or [])
    }
    # Both kept (size), but split by content: family → personal, bicycle →
    # professional-facing (NOT dropped or forced personal for lacking work words).
    assert "personal" in by_realm
    assert "professional" in by_realm


def test_cluster_realm_keeps_personal_entity_personal():
    """A frequency-'detected project' that is really a personal proper noun
    (a partner's name in wedding/holiday chats) must be stored personal, not
    leaked into the shared professional realm."""
    from memee.engine.import_history import _cluster_realm

    personal = _cluster_realm(
        "Martina",
        "wedding and honeymoon planning with my partner Martina; the ceremony "
        "and our anniversary trip",
        "Martina",
    )
    assert personal == "personal"
    work = _cluster_realm(
        "Contoso", "brand campaign positioning and budget for the client launch",
        "Contoso")
    assert work == "professional"


def test_entity_detection_handles_accented_latin_names():
    """Detection must see German/Nordic/Polish/Turkish/Portuguese uppercase, not
    only ASCII + Czech + Cyrillic + Greek."""
    from memee.engine.import_history import _title_case_entities

    assert "Ökostrom" in _title_case_entities("probíhá projekt Ökostrom dále")
    assert "Åberg" in _title_case_entities("meeting with Åberg about the deal")
    assert "Über" in _title_case_entities("the Über account review today")
    assert "Łukasz" in _title_case_entities("notatka od Łukasz o projekcie")
