"""Import of historical agent memory (docs/import-history.md).

The pipeline mirrors the live transcript miner's write discipline — hard
blocklist, PII redaction, realm classification, quality gate — but adds the
episode + profile-fact extractors and a staging-first, reversible batch
on-ramp. These tests assert the counts a dry-run reports, that nothing is
written until ``--commit``, that a commit stages (not activates) by default,
that provenance is stamped for rollback, and that a second run is idempotent.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from memee.cli import cli
from memee.engine.import_history import run_import
from memee.storage.models import Episode, Memory, ProfileFact
from memee.storage.staging import STATUS_ACTIVE, STATUS_STAGED


# ── DB isolation for the pipeline's own session ──────────────────────────
#
# ``run_import`` opens its own session (init_db + get_session), so a test
# has to point both $MEMEE_DB_PATH and config.settings at the same file the
# assertion session reads.


@pytest.fixture
def import_db(tmp_path, monkeypatch):
    db_path = tmp_path / "import.db"
    monkeypatch.setenv("MEMEE_DB_PATH", str(db_path))
    from memee import config

    config.settings = config.Settings(db_path=db_path)
    # A clean dedup cache — a prior test's LSH index must not leak in.
    from memee.engine.quality_gate import _invalidate_dedup_cache

    _invalidate_dedup_cache()
    return db_path


def _assert_session():
    from memee.storage.database import get_session, init_db

    return get_session(init_db())


# ── Synthetic ChatGPT export ─────────────────────────────────────────────


def _node(role, text, ct):
    return {"message": {
        "author": {"role": role},
        "create_time": ct,
        "content": {"content_type": "text", "parts": [text]},
    }}


@pytest.fixture
def chatgpt_export(tmp_path):
    """Three conversations: a correction, a work session, a personal intro."""
    data = [
        {
            "id": "c-correction",
            "title": "Uploader retry work",
            "create_time": 1_700_000_000,
            "mapping": {
                "n1": _node("user", "Add a retry to the uploader in uploader.py", 1),
                "n2": _node("assistant", "Added a retry loop around requests.post.", 2),
                "n3": _node(
                    "user",
                    "No, never call requests.post without a timeout in "
                    "uploader.py — the worker hangs forever and the queue backs up.",
                    3,
                ),
                "n4": _node("assistant", "You are right, I set timeout=10 everywhere.", 4),
                # A system node that must be dropped, not mined.
                "sys": _node("system", "", 0),
            },
        },
        {
            "id": "c-work",
            "title": "Designing the billing schema",
            "create_time": 1_700_100_000,
            "mapping": {
                "m1": _node(
                    "user",
                    "Help me design the billing schema for the new subscriptions "
                    "feature — invoices, line items, and proration.",
                    1,
                ),
                "m2": _node("assistant", "Here is a schema with three tables …", 2),
            },
        },
        {
            "id": "c-personal",
            "title": "Intro",
            "create_time": 1_700_200_000,
            "mapping": {
                "p1": _node(
                    "user",
                    "Hi, my name is Sam and I live in Prague. I prefer concise reviews.",
                    1,
                ),
                "p2": _node("assistant", "Nice to meet you, Tom.", 2),
            },
        },
    ]
    path = tmp_path / "conversations.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


# ── Dry-run ──────────────────────────────────────────────────────────────


def test_dry_run_counts_and_writes_nothing(import_db, chatgpt_export):
    # granular=True opts into per-conversation episodes (default import is
    # memories-only; the Timeline stays a curated log).
    summary = run_import("chatgpt", chatgpt_export, granular=True)  # commit=False default

    assert summary.conversations == 3
    assert summary.lessons == 1          # the "never … without a timeout" anti-pattern
    assert summary.episodes >= 2         # the two substantial conversations
    assert summary.profile_facts >= 2    # name + location (+ preference)
    assert summary.committed is False

    # Nothing was written.
    s = _assert_session()
    assert s.query(Memory).count() == 0
    assert s.query(Episode).count() == 0
    assert s.query(ProfileFact).count() == 0


def test_committed_memory_is_staged_and_hidden_from_search(import_db, chatgpt_export):
    run_import("chatgpt", chatgpt_export, commit=True)

    s = _assert_session()
    memories = s.query(Memory).all()
    assert len(memories) == 1
    assert all(m.status == STATUS_STAGED for m in memories)

    # Staged memories are invisible to the default search surface.
    from memee.engine.search import search_memories

    hits = search_memories(s, "requests.post timeout", limit=10)
    assert all(h.id != memories[0].id for h in _as_memories(hits))


def _as_memories(hits):
    """search_memories may return rows or (memory, score) — normalise."""
    out = []
    for h in hits:
        out.append(h[0] if isinstance(h, tuple) else h)
    return out


def test_active_flag_writes_active(import_db, chatgpt_export):
    run_import("chatgpt", chatgpt_export, commit=True, active=True)

    s = _assert_session()
    memories = s.query(Memory).all()
    assert len(memories) == 1
    assert all(m.status == STATUS_ACTIVE for m in memories)


def test_default_import_writes_no_episodes(import_db, chatgpt_export):
    """A bulk import defaults to memories only — the personal Timeline is a
    curated log, not a 1:1 mirror of every conversation. Episodes are opt-in
    (granular=True or MEMEE_IMPORT_CREATE_EPISODES); memories still land."""
    summary = run_import("chatgpt", chatgpt_export, commit=True)

    assert summary.episodes == 0
    s = _assert_session()
    assert s.query(Episode).count() == 0
    assert s.query(Memory).count() >= 1          # knowledge is still imported

    # The same export with granular=True does populate the Timeline.
    summary_g = run_import("chatgpt", chatgpt_export, granular=True)  # dry-run
    assert summary_g.episodes >= 1


def test_profile_extraction_rejects_false_friends():
    """"jsem z něj nadšený" ("I'm excited about it") is not a location, and
    "mám rád, když …" is a clause, not a stated preference."""
    from memee.engine.import_history import Turn, _extract_profile_facts

    def _t(text):
        try:
            return Turn(role="user", text=text, index=0)
        except TypeError:  # positional dataclass
            return Turn("user", text, 0)

    assert _extract_profile_facts([_t("jsem z něj nadšenej a beru to")]) == {}
    assert _extract_profile_facts([_t("mám rád, když to funguje")]) == {}
    # True positives still land.
    assert _extract_profile_facts([_t("bydlím v Praze")]) == {"location": "Praze"}
    assert _extract_profile_facts([_t("mám rád kávu")]) == {"preferences": "kávu"}


def test_prose_profile_extraction_is_person_and_domain_neutral():
    """A curated third-person bio must yield the right name/role/employer for
    ANY user — a lawyer in London, a doctor in Berlin, a founder in Austin —
    not just the person Memee was first tuned on. Regression against the old
    hardcoded 'Tom' name pattern."""
    from memee.engine.import_history import _profile_facts_from_prose as f

    lawyer = f("Jane Smith is a senior attorney at Dewey, based in London. "
               "She leads the corporate litigation practice.")
    assert lawyer.get("name") == "Jane Smith"
    assert lawyer.get("role", "").lower() == "attorney"
    assert lawyer.get("location") == "London"

    doctor = f("Anna Müller is a physician at Charité, living in Berlin.")
    assert doctor.get("name") == "Anna Müller"
    assert doctor.get("role", "").lower() == "physician"

    founder = f("Marcus Lee founded Globex and serves as CEO. Based in Austin.")
    assert founder.get("name") == "Marcus Lee"

    # And it still works for the original persona — no regression.
    cz = f("Ondřej Hartmann is CEO of Brightside, based in Prague.")
    assert cz.get("name") == "Ondřej Hartmann"
    assert cz.get("role") == "CEO"


def _write_persona_export(tmp_path, projects, noise):
    """Build a ChatGPT-style export for a persona. ``projects`` maps a project
    name → (recurrence, body sentence that names it); ``noise`` is a list of
    off-work chatter. Returns the file path."""
    data, ct = [], 1_700_000_000
    for name, (count, body) in projects.items():
        for i in range(count):
            ct += 1
            data.append({
                "id": f"{name}-{i}", "title": f"{name} notes",
                "create_time": ct,
                "mapping": {"n1": _node("user", body, 1)},
            })
    for j, body in enumerate(noise):
        ct += 1
        data.append({
            "id": f"noise-{j}", "title": "Chat", "create_time": ct,
            "mapping": {"n1": _node("user", body, 1)},
        })
    path = tmp_path / "conversations.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


# Three professions Memee has never been tuned on — each with recurring real
# "projects" stated in that field's own vocabulary, plus personal noise.
_PERSONAS = {
    "lawyer": {
        "projects": {
            "Henderson": (4, "Draft the deposition outline for the Henderson "
                              "matter before the plaintiff's hearing."),
            "Acme": (3, "Review the indemnity clause in the Acme merger "
                        "contract; the liability cap needs negotiating."),
        },
        "noise": ["What temperature do I roast a chicken at?",
                  "Suggest a fun beach for a family holiday in July."],
    },
    "doctor": {
        "projects": {
            "Whipple": (4, "The Whipple patient's diagnosis needs a referral "
                           "and a medication dose adjustment at follow-up."),
            "Cardio": (3, "Update the Cardio clinical trial protocol; the "
                          "treatment endpoint and adverse events changed."),
        },
        "noise": ["What's a good marinade for grilled halloumi?",
                  "Recommend a light novel for the train home."],
    },
    "accountant": {
        "projects": {
            "Vertex": (4, "Reconcile the Vertex ledger and file its VAT return "
                          "before the tax deadline; check the depreciation."),
            "Mercer": (3, "The Mercer audit needs the payroll and invoice "
                          "reconciliation plus the revenue accrual entries."),
        },
        "noise": ["How do I get red wine out of a carpet?",
                  "Plan a weekend hike with the kids near the lake."],
    },
}


@pytest.mark.parametrize("persona", list(_PERSONAS))
def test_import_generalises_across_professions(import_db, tmp_path, persona):
    """End-to-end proof Memee is not a marketing/one-person tool: for a lawyer,
    a doctor, and an accountant alike, the recurring real projects (stated in
    that field's own words) are detected and consolidated into memories while
    the personal chatter is dropped — no LLM, no embeddings, the offline path
    every fresh user hits."""
    spec = _PERSONAS[persona]
    path = _write_persona_export(tmp_path, spec["projects"], spec["noise"])

    summary = run_import("chatgpt", path, min_project=3, commit=True, active=True)

    from memee.storage.models import Project, Memory

    s = _assert_session()
    project_names = " ".join(p.name for p in s.query(Project).all()).lower()
    mem_text = " ".join(
        (m.title or "") + " " + (m.content or "") for m in s.query(Memory).all()
    ).lower()

    for name in spec["projects"]:
        assert name.lower() in project_names, (
            f"{persona}: recurring project {name!r} not detected"
        )
    assert any(n.lower() in mem_text for n in spec["projects"]), (
        f"{persona}: no project memory landed"
    )
    # The personal chatter became neither a project nor dominated the import.
    assert (summary.noise_dropped + summary.noise_conversations) >= 2


def test_provenance_stamped_for_rollback(import_db, chatgpt_export):
    run_import("chatgpt", chatgpt_export, commit=True, granular=True)

    s = _assert_session()
    mem = s.query(Memory).one()
    assert mem.source_agent == "import:chatgpt"
    # The conversation id is the session, so a row is traceable to its origin.
    assert mem.source_session == "c-correction"

    # Episodes carry the importing actor + an import ref (episode idempotence).
    ep = s.query(Episode).filter(Episode.actor == "import:chatgpt").first()
    assert ep is not None
    assert any(r.get("type") == "import" for r in (ep.refs or []))


def test_profile_facts_extracted(import_db, chatgpt_export):
    run_import("chatgpt", chatgpt_export, commit=True)

    s = _assert_session()
    facts = {f.topic: f.content for f in s.query(ProfileFact).all()}
    assert facts.get("name") == "Sam"
    assert "Prague" in facts.get("location", "")


# ── Hard block ───────────────────────────────────────────────────────────


def test_hard_blocked_candidate_is_skipped(import_db, tmp_path):
    data = [{
        "id": "c-secret",
        "title": "docs",
        "create_time": 1,
        "mapping": {
            # A correction is reactive: it needs an assistant turn before it.
            "n0": _node("user", "Put my travel details into the repo README.", 0),
            "n0a": _node("assistant", "Added the passport line to the README.", 0),
            "n1": _node(
                "user",
                "No, never store my passport number: AB1234567 in the repo — "
                "it must stay out of version control entirely.",
                1,
            ),
            "n2": _node("assistant", "Understood, removed it.", 2),
        },
    }]
    path = tmp_path / "conversations.json"
    path.write_text(json.dumps(data), encoding="utf-8")

    summary = run_import("chatgpt", str(path), commit=True)
    assert summary.hard_blocked >= 1
    assert summary.lessons == 0

    s = _assert_session()
    # Nothing containing the passport marker made it to the DB.
    for m in s.query(Memory).all():
        assert "passport number" not in (m.content or "").lower()


# ── Idempotence ──────────────────────────────────────────────────────────


def test_second_run_dedupes(import_db, chatgpt_export):
    first = run_import("chatgpt", chatgpt_export, commit=True)
    second = run_import("chatgpt", chatgpt_export, commit=True)

    assert first.lessons == 1
    # The re-mined lesson merges instead of duplicating.
    assert second.lessons == 0
    assert second.deduped >= 1
    # No new episodes: the conversations were already imported.
    assert second.episodes == 0

    s = _assert_session()
    assert s.query(Memory).count() == 1
    # Episode count is stable across runs.
    assert s.query(Episode).filter(Episode.actor == "import:chatgpt").count() == first.episodes


# ── claude-code adapter ──────────────────────────────────────────────────


def test_claude_code_adapter_over_synthetic_jsonl(import_db, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    lines = [
        json.dumps({
            "type": "user", "sessionId": "cc-1",
            "message": {"role": "user",
                        "content": "Working on the parser. Add error handling."},
        }),
        json.dumps({
            "type": "assistant",
            "message": {"role": "assistant",
                        "content": [{"type": "text", "text": "Added try/except."}]},
        }),
        json.dumps({
            "type": "user",
            "message": {"role": "user",
                        "content": "No, never swallow the exception silently — "
                                   "log it and re-raise so failures are visible."},
        }),
        json.dumps({
            "type": "assistant",
            "message": {"role": "assistant",
                        "content": [{"type": "text", "text": "Fixed: log then re-raise."}]},
        }),
    ]
    (proj / "sess.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    summary = run_import("claude-code", str(proj), commit=True, active=True)
    assert summary.conversations == 1
    assert summary.lessons >= 1

    s = _assert_session()
    mems = s.query(Memory).filter(Memory.source_agent == "import:claude-code").all()
    assert mems
    assert all(m.status == STATUS_ACTIVE for m in mems)


# ── generic adapter ──────────────────────────────────────────────────────


def test_generic_adapter_over_markdown_folder(import_db, tmp_path):
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "runbook.md").write_text(
        "# Deployment runbook\n"
        "Always run database migrations before restarting the API server, "
        "otherwise in-flight requests 500 against the old schema.",
        encoding="utf-8",
    )
    (notes / "todo.txt").write_text("buy milk", encoding="utf-8")

    summary = run_import("generic", str(notes), commit=True, granular=True)
    assert summary.conversations == 2

    s = _assert_session()
    # The runbook is substantial enough to become an episode.
    assert s.query(Episode).count() >= 1


# ── forget --source rollback (CLI) ───────────────────────────────────────


def test_forget_by_source_rolls_back_the_import(import_db, chatgpt_export, monkeypatch):
    run_import("chatgpt", chatgpt_export, commit=True, active=True)

    s = _assert_session()
    assert s.query(Memory).count() == 1

    result = CliRunner().invoke(
        cli, ["forget", "--source", "import:chatgpt", "--purge", "-y"]
    )
    assert result.exit_code == 0, result.output
    assert "Purged" in result.output

    s2 = _assert_session()
    assert s2.query(Memory).filter(
        Memory.source_agent == "import:chatgpt"
    ).count() == 0


def test_forget_by_source_deprecate_keeps_rows(import_db, chatgpt_export):
    run_import("chatgpt", chatgpt_export, commit=True, active=True)

    result = CliRunner().invoke(
        cli, ["forget", "--source", "import:chatgpt", "-y"]
    )
    assert result.exit_code == 0, result.output
    assert "Deprecated" in result.output

    s = _assert_session()
    mem = s.query(Memory).one()
    assert mem.maturity == "deprecated"


# ── CLI dry-run surface ──────────────────────────────────────────────────


def test_cli_dry_run_reports_and_writes_nothing(import_db, chatgpt_export):
    result = CliRunner().invoke(cli, ["import", "chatgpt", chatgpt_export])
    assert result.exit_code == 0, result.output
    assert "would import" in result.output

    s = _assert_session()
    assert s.query(Memory).count() == 0


def test_cli_llm_flag_survives_unreachable_endpoint(import_db, chatgpt_export, monkeypatch):
    """--llm must never crash the import if the endpoint is down — each
    conversation is skipped and logged, the run still succeeds."""
    from memee.engine import llm_extract

    def _fail(conv, **kw):
        return None  # simulate unreachable / unparseable

    monkeypatch.setattr(llm_extract, "extract", _fail)

    result = CliRunner().invoke(
        cli, ["import", "chatgpt", chatgpt_export, "--llm"]
    )
    assert result.exit_code == 0, result.output
    assert "would import" in result.output


# ── Phase 1 + 2: project detection and relevance filter ──────────────────
#
# Three "project" conversations (Contoso ×2, NTL ×2) recurring past the
# min-project threshold, plus three personal-noise conversations (recipe,
# joke, politics). Detection must find Contoso + NTL; the filter must drop the
# noise; the projects must be created.


@pytest.fixture
def mixed_export(tmp_path):
    def conv(cid, title, user_text):
        return {
            "id": cid, "title": title, "create_time": 1_700_000_000,
            "mapping": {
                "u": _node("user", user_text, 1),
                "a": _node("assistant", "Sure, here you go.", 2),
            },
        }

    data = [
        conv("p1", "Contoso brand strategy",
             "Let's work on the Contoso brand positioning for the new campaign."),
        conv("p2", "Contoso PR launch",
             "Draft a Contoso PR brief for the launch — client wants magenta."),
        conv("p3", "NTL activation plan",
             "Plan the NTL activation and the in-store creative for this client."),
        conv("p4", "NTL budget",
             "What NTL budget split do you suggest for the campaign media?"),
        # Personal noise — no project entity, no work vocabulary.
        conv("n1", "Zavařování rajčat",
             "Jak nejlíp zavařit rajčata na zimu? Kolik cukru a soli?"),
        conv("n2", "Vtip o hadovi",
             "Řekni mi vtip o hadovi v rozkroku, ať se zasměju."),
        conv("n3", "Trump volby",
             "Co si myslíš o Trumpových šancích ve volbách?"),
    ]
    path = tmp_path / "conversations.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_detects_recurring_projects_only(import_db, mixed_export):
    summary = run_import("chatgpt", mixed_export, min_project=2)

    # Contoso (×2) and NTL (×2) recur; nothing else does.
    names = {n.lower() for n in summary.projects}
    assert "contoso" in names
    assert "ntl" in names
    # Personal-noise entities never become projects.
    assert not any(x in names for x in ("trump", "rajčat", "hadovi"))


def test_relevance_filter_drops_personal_noise(import_db, mixed_export):
    # Default path: detected projects are consolidated (no embeddings needed),
    # so a fresh user gets memories, and the personal noise is dropped.
    summary = run_import("chatgpt", mixed_export, min_project=2)

    assert summary.consolidated_memories == 2   # Contoso + NTL folded
    assert summary.noise_dropped == 3           # recipe + joke + politics dropped


def test_projects_are_created_on_commit(import_db, mixed_export):
    run_import("chatgpt", mixed_export, min_project=2, commit=True, active=True)

    from memee.storage.models import Project

    s = _assert_session()
    names = {p.name.lower() for p in s.query(Project).all()}
    assert "contoso" in names
    assert "ntl" in names


@pytest.fixture
def multilingual_export(tmp_path):
    """A non-English professional client + a recurring personal entity.

    The professional bucket (a German legal case for client "Steinmann") carries
    NO English/Czech marketing vocabulary — the old ``_cluster_is_work`` gate
    dropped it as noise purely for lacking marketing words, silently discarding
    a German lawyer's real client. The personal bucket (wedding planning with
    "Martina") must still be skipped from a professional-only import.
    """
    def conv(cid, title, user_text):
        return {
            "id": cid, "title": title, "create_time": 1_700_000_000,
            "mapping": {
                "u": _node("user", user_text, 1),
                "a": _node("assistant", "Verstanden, gerne.", 2),
            },
        }

    data = [
        conv("d1", "Steinmann Berufung",
             "Wir bereiten die Berufungsschrift für den Mandanten Steinmann vor. "
             "Die Frist läuft nächste Woche ab."),
        conv("d2", "Steinmann Termin",
             "Für Steinmann brauche ich die Akten und den Termin beim Gericht."),
        # A recurring PERSONAL entity — wedding planning with Martina.
        conv("m1", "Svatba s Martinou",
             "Plánujeme svatbu s Martinou, kde bude hostina a kolik pozvat hostů."),
        conv("m2", "Martina svatba",
             "S Martinou řešíme svatební šaty a rodinnou oslavu příští léto."),
    ]
    path = tmp_path / "conversations.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_non_english_professional_project_survives(import_db, multilingual_export):
    """A frequency-detected professional client with no English marketing vocab
    must be KEPT — recurrence is the work signal, not the language."""
    summary = run_import("chatgpt", multilingual_export, min_project=2)

    names = {n.lower() for n in summary.projects}
    assert "steinmann" in names, "German client must be detected as a project"
    assert summary.consolidated_memories >= 1, (
        "the German professional bucket must be consolidated, not dropped for "
        "lacking English work vocabulary"
    )


def test_personal_entity_dropped_from_professional_only_import(
    import_db, multilingual_export
):
    """The conservative professional-only path keeps professional realm only —
    a recurring personal entity (wedding planning) is skipped, not leaked."""
    summary = run_import("chatgpt", multilingual_export, min_project=2)

    consolidated = {n.lower() for n in summary.consolidated_projects}
    assert "martina" not in consolidated, (
        "a personal-realm bucket must not be consolidated into professional memory"
    )
    # The skipped detected bucket is COUNTED — the tally must not be clobbered by
    # the project-less assignment that follows the detected-project loop.
    assert summary.noise_dropped >= 2, "the dropped personal bucket must be counted"


def test_projects_only_previews_without_extracting(import_db, mixed_export):
    summary = run_import(
        "chatgpt", mixed_export, min_project=2, projects_only=True,
        commit=True, active=True,
    )
    assert summary.projects
    # Preview extracts nothing.
    assert summary.lessons == 0
    assert summary.decisions == 0
    assert summary.episodes == 0

    from memee.storage.models import Project

    s = _assert_session()
    assert s.query(Project).count() >= 2


# ── Phase 3: LLM extraction (mocked — never touches a real endpoint) ──────


def test_llm_extraction_maps_decisions_lessons_facts(import_db, mixed_export, monkeypatch):
    from memee.engine import llm_extract
    from memee.engine.llm_extract import Extraction

    def _fake_extract(conv, **kw):
        # Every relevant conversation yields one of each.
        return Extraction(
            project="Contoso",
            decisions=["Chose magenta over navy for Contoso because salience testing won."],
            facts=["Contoso operates across 27 European markets.",
                   "The campaign launches in Q2."],
            lessons=["Always brief the PR agency two weeks before a launch."],
        )

    monkeypatch.setattr(llm_extract, "extract", _fake_extract)

    summary = run_import(
        "chatgpt", mixed_export, min_project=2, use_llm=True,
        commit=True, active=True, granular=True,
    )

    assert summary.decisions >= 1
    assert summary.lessons >= 1
    assert summary.facts >= 1

    s = _assert_session()
    from memee.storage.models import MemoryType

    types = {m.type for m in s.query(Memory).all()}
    assert MemoryType.DECISION.value in types
    assert MemoryType.LESSON.value in types


def test_llm_extraction_max_one_episode_per_conversation(import_db, mixed_export, monkeypatch):
    from memee.engine import llm_extract
    from memee.engine.llm_extract import Extraction

    def _fake_extract(conv, **kw):
        # Many facts — but they must fold into ONE episode, not a firehose.
        return Extraction(
            project=None,
            facts=[f"Fact number {i} about the work." for i in range(8)],
        )

    monkeypatch.setattr(llm_extract, "extract", _fake_extract)

    summary = run_import(
        "chatgpt", mixed_export, min_project=2, use_llm=True,
        commit=True, active=True,
    )

    # 4 relevant conversations → at most 4 episodes (one each), never 4×8.
    s = _assert_session()
    assert s.query(Episode).count() <= summary.relevant


def test_llm_bad_response_skips_conversation(import_db, mixed_export, monkeypatch):
    from memee.engine import llm_extract

    def _none(conv, **kw):
        return None

    monkeypatch.setattr(llm_extract, "extract", _none)

    summary = run_import("chatgpt", mixed_export, min_project=2, use_llm=True)
    # A bad LLM response must not crash; per-project consolidation falls back to
    # a deterministic fold, so the detected projects still land as memories.
    assert summary.consolidated_memories == 2
    assert summary.decisions == 0
    assert summary.lessons == 0


# ── Robust "thinking model" JSON parsing ─────────────────────────────────


def test_extract_json_from_thinking_reply():
    from memee.engine.llm_extract import extract_json

    reply = (
        "Let me think about this conversation. The key decision here is the "
        "colour choice, and there's one durable fact.\n\n"
        "Okay, here is my answer:\n"
        '{"project": "Contoso", "decisions": ["Chose magenta."], '
        '"facts": ["27 markets."], "lessons": []}'
    )
    obj = extract_json(reply)
    assert obj is not None
    assert obj["project"] == "Contoso"
    assert obj["decisions"] == ["Chose magenta."]


def test_extract_json_takes_last_object_over_reasoning_braces():
    from memee.engine.llm_extract import extract_json

    # A stray {…} in the reasoning must not win over the final answer.
    reply = (
        "I could format it like {draft: incomplete} but instead I'll answer:\n"
        '{"project": null, "decisions": [], "facts": ["final fact"], "lessons": []}'
    )
    obj = extract_json(reply)
    assert obj is not None
    assert obj["facts"] == ["final fact"]


def test_extract_json_returns_none_on_no_json():
    from memee.engine.llm_extract import extract_json

    assert extract_json("I have no idea, sorry.") is None
    assert extract_json("") is None


# ── Claude full-export adapter (projects/ + memories.json + summaries) ────


@pytest.fixture
def claude_export(tmp_path):
    """A miniature Claude data export: two explicit projects, a memories blob,
    and conversations that carry pre-written summaries."""
    root = tmp_path / "claude-export"
    (root / "projects").mkdir(parents=True)

    (root / "projects" / "contoso.json").write_text(json.dumps({
        "uuid": "u-contoso", "name": "Contoso Brand",
        "description": "Brand transformation for Contoso across CEE.",
        "prompt_template": "You are Contoso's brand strategist.",
    }), encoding="utf-8")
    (root / "projects" / "ntl.json").write_text(json.dumps({
        "uuid": "u-ntl", "name": "NTL",
        "description": "Below-the-line PR and activation.",
        "prompt_template": "",
    }), encoding="utf-8")

    (root / "memories.json").write_text(json.dumps([{
        "conversations_memory": (
            "**Work context**\n\n"
            "Ondřej Hartmann is CEO of Brightside.co, a Prague-based AI and brand "
            "strategy consultancy working with Contoso as a key client.\n\n"
            "**Products**\n\n"
            "He also builds Sandcastle, an AI workflow orchestration platform."
        ),
        "project_memories": {
            "u-contoso": "Contoso's brand transformation centres on salience and magenta.",
        },
        "account_uuid": "acc-1",
    }]), encoding="utf-8")

    (root / "conversations.json").write_text(json.dumps([
        {
            "uuid": "c1", "name": "Contoso campaign colours",
            "summary": "Decided to use magenta for the Contoso campaign because "
                       "salience testing beat the safe navy option.",
            "created_at": "2026-01-01T10:00:00Z",
            "chat_messages": [],
        },
        {
            "uuid": "c2", "name": "Recept na guláš",
            "summary": "How to cook a traditional Czech goulash with the right "
                       "amount of paprika and onions.",
            "created_at": "2026-01-02T10:00:00Z",
            "chat_messages": [],
        },
    ]), encoding="utf-8")
    return str(root)


def test_claude_export_creates_explicit_projects(import_db, claude_export):
    summary = run_import("claude", claude_export, commit=True, active=True)

    from memee.storage.models import Project

    s = _assert_session()
    names = {p.name for p in s.query(Project).all()}
    assert "Contoso Brand" in names
    assert "NTL" in names
    # Explicit projects, so projects_created reflects the projects/ folder.
    assert summary.projects_created >= 2


def test_claude_export_imports_memory_blob_and_profile(import_db, claude_export):
    summary = run_import("claude", claude_export, commit=True, active=True)

    s = _assert_session()
    # The curated bio blob became professional memories (facts).
    assert summary.facts >= 1
    # And at least the name profile fact was parsed from the third-person prose.
    facts = {f.topic: f.content for f in s.query(ProfileFact).all()}
    assert any("Ondřej" in (v or "") for v in facts.values())


def test_claude_export_uses_summaries_and_filters_noise(import_db, claude_export):
    summary = run_import("claude", claude_export, commit=True, active=True)

    # The Contoso conversation is relevant; the goulash recipe is noise.
    assert summary.relevant == 1
    assert summary.noise_conversations == 1


def test_prose_company_does_not_bleed_past_the_sentence():
    """'CEO of Vertex Advisory. He also…' must capture 'Vertex Advisory', not
    'Vertex Advisory. He'."""
    from memee.engine.import_history import _profile_facts_from_prose

    facts = _profile_facts_from_prose(
        "Tomas Novak is CEO of Vertex Advisory. He also mentors founders.")
    assert facts.get("company") == "Vertex Advisory"
