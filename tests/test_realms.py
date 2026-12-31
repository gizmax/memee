"""F1 — three realms of memory: schema, classification, PII, policy.

Covers the write-side half of F1: the ``realm`` / ``sensitivity`` columns and
their safe defaults, the per-brain ``policy`` blob, the realm/sensitivity
predicates, the PII regex cascade, the hard blocklist, and the wiring of
``plugins.on_record`` into the MCP write path so a recorded memory is
classified before it is committed.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from memee import plugins, redaction
from memee.storage import realms
from memee.storage.models import Brain, Memory, MaturityLevel, MemoryType


def _run(coro):
    return asyncio.run(coro)


def _mk(session, *, title="A durable pattern", content="Use parameterized queries always.",
        realm=None, sensitivity=None, mtype=MemoryType.PATTERN.value):
    m = Memory(type=mtype, title=title, content=content,
               maturity=MaturityLevel.HYPOTHESIS.value)
    if realm is not None:
        m.realm = realm
    if sensitivity is not None:
        m.sensitivity = sensitivity
    session.add(m)
    session.flush()
    return m


# ── Schema: defaults + explicit ──────────────────────────────────────────


def test_realm_sensitivity_default_professional_internal(session):
    m = _mk(session)
    session.commit()
    session.refresh(m)
    assert m.realm == "professional"
    assert m.sensitivity == "internal"


def test_realm_sensitivity_explicit_preserved(session):
    m = _mk(session, realm="personal", sensitivity="secret")
    session.commit()
    session.refresh(m)
    assert m.realm == "personal"
    assert m.sensitivity == "secret"


def test_backward_compat_existing_memory_is_professional_internal(session):
    """A plain insert with nothing set lands on the pre-F1 defaults."""
    m = Memory(type=MemoryType.LESSON.value, title="Legacy row",
               content="Recorded before realms existed.")
    session.add(m)
    session.commit()
    session.refresh(m)
    assert (m.realm, m.sensitivity) == ("professional", "internal")


# ── Brain.policy round-trip ──────────────────────────────────────────────


def test_brain_policy_round_trip(session):
    brain = session.get(Brain, "default")
    assert brain is not None
    brain.policy = {"allowed_realms": ["professional", "project"],
                    "sharing": {"personal": False}}
    session.commit()
    session.expire_all()
    reloaded = session.get(Brain, "default")
    assert reloaded.policy["allowed_realms"] == ["professional", "project"]
    assert reloaded.policy["sharing"]["personal"] is False


def test_brain_policy_defaults_to_none_then_default_policy(session):
    """A brain with no stored policy reads as the safe default policy."""
    pol = realms.current_brain_policy(session)
    assert set(pol["allowed_realms"]) == set(realms.ALL_REALMS)
    # personal sharing OFF by default
    assert pol["sharing"]["personal"] is False
    assert pol["sharing"]["professional"] is True


# ── Realm / sensitivity predicates ───────────────────────────────────────


def test_realm_clause_filters(session):
    _mk(session, title="work pattern", realm="professional")
    _mk(session, title="a personal note", realm="personal")
    _mk(session, title="project task", realm="project")
    session.commit()

    prof = session.query(Memory).filter(realms.realm_clause(["professional"])).all()
    assert {m.realm for m in prof} == {"professional"}

    non_personal = session.query(Memory).filter(
        realms.realm_clause(["professional", "project"])
    ).all()
    assert "personal" not in {m.realm for m in non_personal}
    assert len(non_personal) == 2


def test_realm_clause_none_matches_all(session):
    _mk(session, realm="professional")
    _mk(session, realm="personal")
    session.commit()
    everything = session.query(Memory).filter(realms.realm_clause(None)).all()
    assert len(everything) == 2


def test_realm_clause_professional_admits_null_legacy():
    """A set including professional also admits NULL (defensive, mirrors brains).

    The live column is NOT NULL so a NULL row can't exist via the ORM, but the
    predicate must still fail *open* into the default realm — asserted at the
    SQL-compilation level."""
    prof_sql = str(realms.realm_clause(["professional"]).compile(
        compile_kwargs={"literal_binds": True}))
    assert "IS NULL" in prof_sql
    personal_sql = str(realms.realm_clause(["personal"]).compile(
        compile_kwargs={"literal_binds": True}))
    assert "IS NULL" not in personal_sql


def test_realm_sql_fragment_and_params(session):
    _mk(session, realm="personal")
    _mk(session, realm="professional")
    session.commit()
    frag, params = realms.realm_sql("memories", ["personal"])
    assert "memories.realm IN" in frag
    # professional not requested → no NULL admission
    assert "IS NULL" not in frag
    from sqlalchemy import text as _t
    rows = session.execute(
        _t(f"SELECT COUNT(*) FROM memories WHERE {frag}"), params
    ).scalar()
    assert rows == 1


def test_sensitivity_ceiling_clause(session):
    _mk(session, title="pub", sensitivity="public")
    _mk(session, title="int", sensitivity="internal")
    _mk(session, title="conf", sensitivity="confidential")
    _mk(session, title="sec", sensitivity="secret")
    session.commit()
    got = session.query(Memory).filter(
        realms.sensitivity_ceiling_clause("internal")
    ).all()
    assert {m.sensitivity for m in got} == {"public", "internal"}


def test_sensitivity_rank_order():
    assert realms.sensitivity_rank("public") < realms.sensitivity_rank("internal")
    assert realms.sensitivity_rank("confidential") < realms.sensitivity_rank("secret")
    assert realms.sensitivities_up_to("confidential") == (
        "public", "internal", "confidential")


# ── Policy helpers ───────────────────────────────────────────────────────


def test_realm_allowed_and_sharing_allowed():
    pol = realms.default_policy()
    assert realms.realm_allowed(pol, "personal") is True
    assert realms.sharing_allowed(pol, "professional", "all") is True
    # personal never shares beyond the owner by default
    assert realms.sharing_allowed(pol, "personal", "all") is False
    # sharing to the owner's own personal scope is always fine
    assert realms.sharing_allowed(pol, "personal", "personal") is True


# ── Realm classification heuristic ───────────────────────────────────────


@pytest.mark.parametrize("text,expected", [
    ("Honza bydlí v Praze", "personal"),
    ("My wife likes tea", "personal"),
    ("nepoužívej eval() na uživatelský vstup", "professional"),
    ("Always use parameterized SQL queries", "professional"),
    ("working on the campaign for client X", "project"),
    ("aktuálně dělám kampaň pro klienta", "project"),
    # Personal realm must protect non-EN/CZ users too, or their family/home
    # facts leak into shared professional briefings.
    ("Meine Frau und ich wohnen in Berlin", "personal"),   # German
    ("Mes enfants vont à l'école", "personal"),            # French
    ("Mi esposa y mi hija", "personal"),                   # Spanish
    ("Mia moglie e i miei figli", "personal"),             # Italian
    ("Moja żona i moje dzieci", "personal"),               # Polish
    # A holiday is personal — not a work trip.
    ("pojedu na dovolenou do Berlína", "personal"),        # CZ holiday
    ("I am going on holiday to Berlin", "personal"),       # EN holiday
    ("Ich mache Urlaub in Berlin", "personal"),            # DE holiday
    # ...but a business trip is work, not personal.
    ("planning a business trip to meet the supplier", "professional"),
    # Casual family + pets + home life (loop iter 6 — these were filed
    # professional and could leak into team-shared memory on a Pro brain).
    ("called my mom about her birthday and the family dinner", "personal"),
    ("took my dog Rex to the vet, he is my pet", "personal"),
    ("volal jsem mámě ohledně rodinné oslavy", "personal"),
    ("vzal jsem psa k veterináři", "personal"),
    # ...but a family BUSINESS is still work, and "mám na to čas" ≠ "máma".
    ("rodinný podnik potřebuje nový web a marketing", "professional"),
    ("mám na to čas a nasadím API službu", "professional"),
])
def test_classify_realm(text, expected):
    assert realms.classify_realm(text) == expected


# ── PII regex classification ─────────────────────────────────────────────


@pytest.mark.parametrize("text,expected", [
    ("email me at john.doe@example.com", "confidential"),
    ("call +420 777 123 456", "confidential"),
    ("IBAN CZ6508000000192000145399", "confidential"),
    ("card 4111 1111 1111 1111", "secret"),        # valid Luhn
    ("rodné číslo 900101/1234", "secret"),
    ("SSN 123-45-6789", "secret"),
    ("just a normal engineering note", "internal"),
])
def test_classify_sensitivity(text, expected):
    assert redaction.classify_sensitivity(text) == expected


def test_luhn_rejects_invalid_card_number():
    # 16 digits but not Luhn-valid → not treated as a card → stays internal.
    assert redaction.classify_sensitivity("order 1234567812345678") == "internal"


def test_redact_pii_scrubs_above_ceiling():
    txt = "reach me a@b.com or +420 777 123 456, card 4111 1111 1111 1111"
    out = redaction.redact_pii(txt, "internal")
    assert "a@b.com" not in out
    assert "4111" not in out
    assert "[REDACTED]" in out


def test_redact_pii_keeps_at_or_below_ceiling():
    # confidential ceiling keeps email/phone but still scrubs secret-tier ids
    txt = "email a@b.com and rodné číslo 900101/1234"
    out = redaction.redact_pii(txt, "confidential")
    assert "a@b.com" in out
    assert "900101/1234" not in out


def test_redact_secrets_behaviour_unchanged():
    """The pre-F1 credential scrub must be byte-for-byte the same."""
    bad = "key=sk-abcdefghijklmnopqrstuvwxyz1234 and AKIAABCDEFGHIJKLMNOP tail"
    out = redaction.redact_secrets(bad)
    assert out.count("[REDACTED]") == 2
    assert "sk-abc" not in out and "AKIAABCD" not in out


def test_redact_secrets_covers_modern_key_formats():
    """redact_secrets must catch the current LLM key formats and other common
    credentials — a miss leaks on every outbound path (loop iter 5, agent N).
    Fake tokens only."""
    samples = {
        "sk-ant": "sk-ant-api03-" + "A" * 90,
        "sk-proj": "sk-proj-" + "B" * 70,
        "github_pat": "github_pat_" + "1" * 30 + "_abcDEF",
        "google": "AIzaSy" + "D" * 33,
        "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N",
        "bearer": "Authorization: Bearer abcdef1234567890xyz",
        "password": "password=hunter2secret",
        "pgurl": "postgres://admin:s3cr3tpw@db.example.com:5432/app",
        "pemkey": "-----BEGIN RSA PRIVATE KEY-----\nMIIEabc\n-----END RSA PRIVATE KEY-----",
    }
    for name, sample in samples.items():
        assert "[REDACTED]" in redaction.redact_secrets(sample), f"missed {name}"

    # And these must NOT be over-redacted (ordinary content).
    for benign in (
        "id 550e8400-e29b-41d4-a716-446655440000",
        "commit abc1234def5678 landed",
        "the function returns quickly",
    ):
        assert "[REDACTED]" not in redaction.redact_secrets(benign), benign


def test_is_hard_blocked_catches_modern_keys():
    """is_hard_blocked shares SECRET_RE — the new formats must block at write."""
    from memee.storage.realms import is_hard_blocked

    assert is_hard_blocked("sk-ant-api03-" + "A" * 90)
    assert is_hard_blocked("here is a github_pat_" + "1" * 30 + "_abcDEF token")


def test_ner_and_llm_tiers_are_noop_stubs():
    assert redaction.detect_pii_ner("anything") == []
    assert redaction.classify_sensitivity_llm("anything") is None


# ── Hard blocklist ───────────────────────────────────────────────────────


@pytest.mark.parametrize("text,blocked", [
    ("his passport number is 12345678", True),
    ("rodné číslo 900101/1234", True),
    ("SSN 123-45-6789", True),
    ("criminal record: none", True),
    ("token sk-abcdefghijklmnopqrstuvwxyz1234", True),      # credentials
    ("use Passport.js for authentication", False),           # not a doc number
    ("the project deadline is friday", False),
    ("normal institutional knowledge", False),
])
def test_is_hard_blocked(text, blocked):
    assert realms.is_hard_blocked(text) is blocked


# The labelled-assignment branch of SECRET_RE used to accept any 6+ character
# value, so ordinary English about credentials matched: an episode whose
# summary said "add a token: parameter to the client" was hard-blocked and
# silently dropped by the SessionEnd miner. The value now has to look like a
# credential — a digit, one of ``_-./+=``, or 20+ characters.
@pytest.mark.parametrize("prose", [
    "Add a token: parameter to the client",
    "api_key: undefined",
    "secret: rotation procedure",
    "the auth_token: header must be present on every request",
    "password: rotation policy review scheduled",
])
def test_prose_about_credentials_is_not_hard_blocked(prose):
    assert realms.is_hard_blocked(prose) is False


@pytest.mark.parametrize("secret", [
    "password=hunter2secret",
    "DB_SECRET=supersecretvalue123",
    "Authorization: Bearer abcdefghijklmnopqrstuvwx",
    'password: "correcthorsebatterystaple"',
    "api-key = abc_def_ghi",
    "postgres://user:pa55word@db.internal:5432/app",
])
def test_real_credentials_still_hard_block(secret):
    assert realms.is_hard_blocked(secret) is True


# ── on_record classification (default handler) ───────────────────────────


def test_default_on_record_classifies_when_unset():
    m = Memory(type="pattern", title="Honza bydlí v Praze",
               content="a personal fact about the user")
    plugins.call("on_record", m)
    assert m.realm == "personal"
    assert m.sensitivity == "internal"


def test_default_on_record_respects_explicit_values():
    m = Memory(type="pattern", title="Honza bydlí v Praze",
               content="my wife's phone is +420 777 123 456")
    m.realm = "professional"       # caller chose explicitly
    m.sensitivity = "public"
    plugins.call("on_record", m)
    assert m.realm == "professional"
    assert m.sensitivity == "public"


# ── on_record is actually wired into the MCP write path ──────────────────


def _inject(monkeypatch, session):
    import memee.mcp_server as mod
    monkeypatch.setattr(mod, "_get_session", lambda: session)


def test_memory_record_sets_realm_and_sensitivity(monkeypatch, session):
    from memee.mcp_server import memory_record
    _inject(monkeypatch, session)
    out = json.loads(_run(memory_record(
        type="observation",
        title="Honza bydlí v Praze a má rád čaj",
        content="Personal fact: he lives in Prague and enjoys tea.",
        tags="personal",
    )))
    assert out["status"] == "recorded", out
    assert out["memory"]["realm"] == "personal"
    assert out["memory"]["sensitivity"] == "internal"


def test_memory_record_professional_default(monkeypatch, session):
    from memee.mcp_server import memory_record
    _inject(monkeypatch, session)
    out = json.loads(_run(memory_record(
        type="pattern",
        title="Prefer parameterized SQL",
        content="Always bind parameters to avoid injection.",
        tags="security,sql",
    )))
    assert out["status"] == "recorded", out
    assert out["memory"]["realm"] == "professional"
    assert out["memory"]["sensitivity"] == "internal"


def test_memory_record_email_becomes_confidential(monkeypatch, session):
    from memee.mcp_server import memory_record
    _inject(monkeypatch, session)
    out = json.loads(_run(memory_record(
        type="observation",
        title="Team contact for the deploy pipeline",
        content="Ping the release owner at release-team@corp.example.com first.",
        tags="ops",
    )))
    assert out["status"] == "recorded", out
    assert out["memory"]["sensitivity"] == "confidential"


def test_memory_record_hard_block_rejected(monkeypatch, session):
    from memee.mcp_server import memory_record
    _inject(monkeypatch, session)
    out = json.loads(_run(memory_record(
        type="observation",
        title="User identity note",
        content="His rodné číslo is 900101/1234, keep it on file.",
        tags="personal",
    )))
    assert out["status"] == "rejected"
    assert "hard_blocked" in out["reason"]
    # Nothing was stored.
    assert session.query(Memory).count() == 0


def test_antipattern_record_hard_block_rejected(monkeypatch, session):
    from memee.mcp_server import antipattern_record
    _inject(monkeypatch, session)
    out = json.loads(_run(antipattern_record(
        title="Do not paste live credentials",
        trigger="pasting token sk-abcdefghijklmnopqrstuvwxyz1234 into a memory",
        consequence="secret leaks",
        severity="critical",
    )))
    assert out["status"] == "rejected"
    assert "hard_blocked" in out["reason"]


def test_decision_record_classifies(monkeypatch, session):
    from memee.mcp_server import decision_record
    _inject(monkeypatch, session)
    out = json.loads(_run(decision_record(
        chosen="Postgres",
        title="Database engine for the billing service",
        alternatives='[{"name": "MySQL", "reason_rejected": "weaker JSON"}]',
    )))
    assert out["status"] == "recorded", out
    m = session.get(Memory, out["decision"]["memory_id"])
    assert m.realm == "professional"
    assert m.sensitivity == "internal"


def test_canon_list_withholds_personal_and_confidential(monkeypatch, session):
    """canon_list is the shareable "organizational truth" — a personal-realm or
    over-sensitive memory must not leak there just because it matured to canon."""
    from memee.mcp_server import canon_list

    _inject(monkeypatch, session)
    pro = _mk(session, title="Shareable canon rule for the team",
              content="Always set a timeout on outbound calls.",
              realm="professional", sensitivity="internal")
    pro.maturity = MaturityLevel.CANON.value
    personal = _mk(session, title="Private canon about my home life",
                   content="My family lives at a private address.",
                   realm="personal", sensitivity="internal")
    personal.maturity = MaturityLevel.CANON.value
    secret = _mk(session, title="Confidential canon with a contact",
                 content="Reach the owner at owner@example.com.",
                 realm="professional", sensitivity="confidential")
    secret.maturity = MaturityLevel.CANON.value
    session.commit()
    # canon_list closes the (injected) session in its finally block, so capture
    # ids before the call — reading them after would hit a detached instance.
    pro_id, personal_id, secret_id = pro.id, personal.id, secret.id

    out = json.loads(_run(canon_list()))
    ids = {c["id"] for c in out["canon"]}
    assert pro_id in ids
    assert personal_id not in ids, "personal canon leaked through canon_list"
    assert secret_id not in ids, "confidential canon leaked through canon_list"
