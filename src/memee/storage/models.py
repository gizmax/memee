"""SQLAlchemy 2.0 models for Memee institutional memory."""

import os
import re
import uuid
from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    event,
    text as sa_text,
)
from sqlalchemy.orm import DeclarativeBase, relationship


class Base(DeclarativeBase):
    pass


def new_id() -> str:
    return str(uuid.uuid4())


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ── Multi-brain namespacing (Wave 5.3) ──
#
# A ``Brain`` is a namespace *above* Project. Ids are deterministic slugs of
# the brain name so the active brain can be resolved without a session lookup
# (the ``Memory.brain_id`` column default is a pure function of the
# environment). The "default" brain has the fixed id ``"default"``; a DB that
# never sets ``MEMEE_BRAIN`` behaves exactly as it did before this feature —
# every row lands in, and is read from, the default brain.

DEFAULT_BRAIN_ID = "default"
DEFAULT_BRAIN_NAME = "default"


def brain_slug(name: str) -> str:
    """Deterministic id for a brain name: lowercase, non-alnum → ``-``.

    Empty / whitespace names collapse to the default brain so a stray
    ``MEMEE_BRAIN=`` never produces an un-resolvable id.
    """
    cleaned = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return cleaned[:36] or DEFAULT_BRAIN_ID


def current_brain_id() -> str:
    """Id of the active brain, from ``MEMEE_BRAIN`` (default ``"default"``).

    Read from the environment (not the ``Settings`` singleton) so it stays a
    cheap, import-safe pure function usable as a column default — and so a
    per-invocation ``MEMEE_BRAIN`` / ``--brain`` override is honoured without
    rebuilding settings. Returns the fixed ``DEFAULT_BRAIN_ID`` when unset.
    """
    raw = os.environ.get("MEMEE_BRAIN", "").strip()
    if not raw:
        return DEFAULT_BRAIN_ID
    return brain_slug(raw)


# ── Enums ──


class MemoryType(str, Enum):
    PATTERN = "pattern"
    DECISION = "decision"
    ANTI_PATTERN = "anti_pattern"
    LESSON = "lesson"
    OBSERVATION = "observation"


class MaturityLevel(str, Enum):
    HYPOTHESIS = "hypothesis"
    TESTED = "tested"
    VALIDATED = "validated"
    CANON = "canon"
    DEPRECATED = "deprecated"


class Severity(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


# ── Core Tables ──


# ── Multi-user models (User, Team) live in the `memee-team` package ──
# On import, memee-team adds `User` and `Team` SQLAlchemy models to the
# same metadata as `Organization`, with cross-references via ForeignKey.


class Brain(Base):
    """A memory namespace above Project (Wave 5.3).

    One engine can hold several brains; every read/write is scoped to the
    active one (``MEMEE_BRAIN`` / ``current_brain_id``). ``id`` is the
    deterministic ``brain_slug(name)`` so it can be assigned at write time
    without a session round-trip. The default brain (``id="default"``) is
    seeded on table creation and on ``init_db``; a single-user DB lives
    entirely inside it and sees no behavioural change.
    """
    __tablename__ = "brains"

    id = Column(String(36), primary_key=True, default=DEFAULT_BRAIN_ID)
    name = Column(String(255), nullable=False, unique=True)
    slug = Column(String(36), nullable=False, unique=True)
    created_at = Column(DateTime, default=utcnow)

    # Per-brain policy (F1). A free-form JSON blob carrying the brain's
    # edition and privacy switches: which realms are allowed, whether the
    # personal realm may be shared, sensitivity ceilings, etc. Read through
    # ``storage.realms.current_brain_policy`` which supplies safe defaults
    # for a NULL/legacy value (all realms allowed, personal sharing OFF), so
    # a brain created before this column existed behaves exactly as before.
    # Nullable + Python-side ``default=dict`` — no destructive backfill.
    policy = Column(JSON, default=dict)


class Organization(Base):
    """Tenancy container. In OSS there is a single default org created at
    init time; it exists because every Project must belong to one. The paid
    `memee-team` package adds Users and Teams under the same Organization.
    """
    __tablename__ = "organizations"

    id = Column(String(36), primary_key=True, default=new_id)
    name = Column(String(255), nullable=False, unique=True)
    created_at = Column(DateTime, default=utcnow)

    projects = relationship("Project", back_populates="organization")


class Project(Base):
    __tablename__ = "projects"

    id = Column(String(36), primary_key=True, default=new_id)
    organization_id = Column(String(36), ForeignKey("organizations.id"), nullable=False)
    name = Column(String(255), nullable=False)
    path = Column(Text)
    description = Column(Text)
    tags = Column(JSON, default=list)
    stack = Column(JSON, default=list)
    created_at = Column(DateTime, default=utcnow)
    last_active = Column(DateTime)

    organization = relationship("Organization", back_populates="projects")
    memories = relationship(
        "ProjectMemory",
        back_populates="project",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    __table_args__ = (
        UniqueConstraint("organization_id", "path", name="uq_org_path"),
    )


class ProjectAlias(Base):
    """A former path or (normalized) name of a merged project."""

    __tablename__ = "project_aliases"

    alias = Column(String(512), primary_key=True)
    project_id = Column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )


class Memory(Base):
    __tablename__ = "memories"

    id = Column(String(36), primary_key=True, default=new_id)
    # Tenancy boundary. In single-user OSS this is always set to the default
    # org at record time; in memee-team every write sets it to the acting
    # user's org and every visibility query filters by it. Nullable on the
    # column so that legacy DBs upgrade without a destructive backfill — the
    # ``init_db`` bootstrap backfills NULLs to the default org in-place.
    organization_id = Column(String(36), ForeignKey("organizations.id"))
    # Brain namespace (Wave 5.3). Nullable so legacy DBs upgrade without a
    # destructive backfill (the ``init_db`` bootstrap fills NULLs to the
    # default brain in place, and every read treats NULL as the default
    # brain). The Python-side ``default`` resolves the active brain at INSERT
    # time from ``MEMEE_BRAIN`` — no write path has to pass it explicitly, so
    # single-user behaviour is unchanged.
    brain_id = Column(
        String(36), ForeignKey("brains.id"), default=current_brain_id
    )
    type = Column(String(20), nullable=False)
    maturity = Column(String(20), nullable=False, default=MaturityLevel.HYPOTHESIS.value)
    title = Column(String(500), nullable=False)
    content = Column(Text, nullable=False)
    summary = Column(Text)
    tags = Column(JSON, default=list)
    context = Column(JSON, default=dict)

    # Vector embedding, stored as JSON. Dimension is config-driven
    # (MEMEE_EMBED_DIM, default 256 for Qwen3-Embedding-0.6B via MRL) and this
    # column is dimension-agnostic — swapping the model needs no schema
    # migration, only a re-embed (``memee embed --rebuild``).
    # None is SQL NULL, not the JSON text ``null``: "has no vector yet" is asked in SQL.
    embedding = Column(JSON(none_as_null=True))

    # Quality gate
    source_type = Column(String(20), default="unknown")  # "human", "llm", "import"
    quality_score = Column(Float)                         # 1-5 heuristic score

    # Authoritative flag (v2.3.1): policies, personas, hard org constraints
    # that must surface in the briefing for any task whose tags overlap,
    # regardless of cosine/BM25 score. The smart router's Layer 0.5 reads
    # this. Set via ``memee record … --authoritative`` or the
    # ``memory_record`` MCP tool's ``is_authoritative`` parameter.
    # Default False keeps every existing memory unchanged on upgrade.
    is_authoritative = Column(Boolean, default=False, nullable=False)

    # Confidence (v2.4.0: Beta-Binomial posterior)
    #
    # ``confidence_score`` is the derived posterior mean α/(α+β), kept
    # populated on every update for backward compatibility with the
    # 30+ callsites that read it. The two Beta parameters are the
    # source of truth: each successful validation contributes
    # ``+w`` to alpha; each invalidation contributes ``+w`` to beta,
    # where ``w`` is the scope/source-weighted evidence count
    # (cross-project + cross-model + diminishing returns + source
    # quality folded in). Beta(1, 1) is a uniform prior with mean 0.5
    # — matches the legacy ``default=0.5`` on confidence_score so
    # fresh memories keep their day-1 behaviour.
    #
    # Credible intervals (`engine/confidence.confidence_hdi`) are the
    # exact Beta-distribution quantiles, replacing the pre-v2.4.0
    # ad-hoc ``conf ± 1/√(n+1)`` heuristic. See
    # docs/memee-2026-roadmap.md (Tier 1.2) for the math anchor
    # (Bayes Rules! ch. 3; Paun et al. 2018).
    confidence_score = Column(Float, default=0.5)
    alpha = Column(Float, default=1.0, nullable=False)
    beta = Column(Float, default=1.0, nullable=False)
    validation_count = Column(Integer, default=0)
    invalidation_count = Column(Integer, default=0)
    application_count = Column(Integer, default=0)
    project_count = Column(Integer, default=0)

    # Denormalized counters — avoid N+1 lazy loads in update_confidence
    validated_project_ids = Column(JSON, default=list)    # List of project ids
    same_project_val_counts = Column(JSON, default=dict)  # {project_id: count}
    model_families_seen = Column(JSON, default=list)      # Unique model family strings

    # Lifecycle
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, onupdate=utcnow)
    last_validated_at = Column(DateTime)
    last_applied_at = Column(DateTime)
    expires_at = Column(DateTime)
    deprecated_at = Column(DateTime)
    deprecated_reason = Column(Text)

    # v2.4.5 — FSRS-light per-memory decay (Tier 1.5 from
    # docs/memee-2026-roadmap.md). Each memory carries its own
    # ``half_life`` (in days). Predicted retrievability at time t is
    # R(t) = 2^(-Δt/h) where Δt is days since ``last_retrieved``.
    # Successful validation stretches the half-life (recall is itself
    # consolidation, per Wozniak SM-2 and FSRS / Ye et al. KDD 2022 —
    # the Anki 23.10+ default). Layer 0.7 reads this signal instead
    # of the pre-v2.4.5 global 30-day staleness cliff.
    #
    # Default 14 days mirrors FSRS' initial stability; that's roughly
    # "remember a fresh fact for two weeks before recall noticeably
    # slips" under the Ebbinghaus power-law fit. Bumps to weeks /
    # months as a memory accumulates validations.
    half_life = Column(Float, default=14.0, nullable=False)
    last_retrieved = Column(DateTime)

    # Scope: personal → team → org. In OSS only `personal` is used;
    # memee-team activates team/org with its own User/Team tables and wires
    # the FKs loosely (no hard constraint at the OSS layer).
    scope = Column(String(20), default="personal")
    owner_id = Column(String(36))
    team_id = Column(String(36))
    promoted_from = Column(String(36))   # Original memory ID if promoted

    # Source tracking
    source_agent = Column(String(255))
    source_model = Column(String(100))
    source_session = Column(String(255))
    source_commit = Column(String(40))
    source_url = Column(Text)            # Where it came from: PR URL, Slack link, etc.
    model_count = Column(Integer, default=0)

    # Evidence ledger: provenance chain
    evidence_chain = Column(JSON, default=list)  # [{type, ref, timestamp, agent, outcome}]

    # Staging (v2.4.21 — plan 4.4). ``active`` is the normal state and the
    # only one the org ever sees. ``staged`` is a holding pen: the row went
    # through the quality gate exactly like any other (validated, deduped,
    # scored) but is deliberately withheld from every read surface — router
    # briefing, search results, propagation, dream promotion, packs, CMAM —
    # until a human runs ``memee stage commit``. It is the write-path
    # equivalent of a draft: an agent that is *fairly* sure records staged,
    # and nothing downstream learns from it until somebody says so.
    #
    # ``server_default='active'`` (not just a Python default) so legacy rows
    # and raw-SQL inserts converge on visible, never on invisible — a
    # migration that silently hid the whole knowledge base would be the
    # worst possible failure mode here.
    status = Column(
        String(20),
        nullable=False,
        default="active",
        server_default=sa_text("'active'"),
    )

    # Dedup bookkeeping — how many near-duplicates have been merged into this memory.
    # Used by the quality gate to halt over-aggressive clustering at team/org scope
    # (flag for manual review once a single memory absorbs too many near-dupes).
    merge_count = Column(Integer, default=0)

    # Write-time contradiction flag (v2.4.22 — plan 4.2). Set True when the
    # quality gate finds this memory contradicts an existing one at record
    # time (semantic cross-encoder when available, lexical negation fallback
    # otherwise). The counterparty is recorded as a ``contradicts``
    # MemoryConnection; this denormalized boolean lets the router mention the
    # conflict on the briefing bullet without joining the edge table on the
    # hot path. Default False, server_default 0 — every legacy row upgrades
    # conflict-free, and the write path only ever sets it on a real clash.
    has_conflict = Column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa_text("0"),
    )

    # Memory realm (F1 — three realms of memory). The user-facing facade over
    # the privacy model: ``professional`` (work knowledge — today's canon),
    # ``personal`` (facts/preferences about the user), ``project`` (current
    # per-project work). Classified at write time by ``plugins.on_record``
    # (see ``storage.realms``), never overwriting a value the caller set.
    #
    # ``server_default='professional'`` (not just the Python default) so every
    # legacy row and raw-SQL insert converges on the work realm — i.e. the
    # exact pre-F1 behaviour where every memory was institutional knowledge.
    realm = Column(
        String(20),
        nullable=False,
        default="professional",
        server_default=sa_text("'professional'"),
    )

    # Sensitivity axis (F1). ``public`` < ``internal`` < ``confidential`` <
    # ``secret``. Governs redaction and the sharing ceiling. Classified at
    # write time from the content (PII cascade in ``redaction``); the hard
    # blocklist (ID documents, API keys …) is rejected before it ever gets a
    # sensitivity. ``server_default='internal'`` keeps legacy rows at the safe
    # default — shareable within work agents, never auto-public.
    sensitivity = Column(
        String(20),
        nullable=False,
        default="internal",
        server_default=sa_text("'internal'"),
    )

    # Relations. `cascade="all, delete-orphan"` + `passive_deletes=True` lets
    # SQLAlchemy hand off cascade to the DB (ON DELETE CASCADE on the FK side)
    # so bulk deletes don't trigger N+1 loads and raw SQL deletes still clean
    # up dangling child rows.
    projects = relationship(
        "ProjectMemory",
        back_populates="memory",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    validations = relationship(
        "MemoryValidation",
        back_populates="memory",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    decision = relationship(
        "Decision",
        back_populates="memory",
        uselist=False,
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    anti_pattern = relationship(
        "AntiPattern",
        back_populates="memory",
        uselist=False,
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    revisions = relationship(
        "MemoryRevision",
        back_populates="memory",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="MemoryRevision.rev",
    )

    __table_args__ = (
        Index("ix_memories_type", "type"),
        Index("ix_memories_maturity", "maturity"),
        Index("ix_memories_confidence", "confidence_score"),
        Index("ix_memories_org", "organization_id"),
        # Wave 5.3: every scoped read filters by brain. Leading-column index
        # so ``WHERE brain_id = :b`` (or the default-brain OR-NULL variant)
        # is a seek rather than a scan once multiple brains coexist.
        Index("ix_memories_brain", "brain_id"),
        # Composite indexes for the multi-tenant hot paths: scoped type+maturity
        # filters are what powers search + briefing selection, and the org_id
        # prefix lets memee-team partition without a second lookup.
        Index("ix_memories_org_type_maturity", "organization_id", "type", "maturity"),
        Index("ix_memories_org_scope", "organization_id", "scope"),
        # F1: realm filtering is on every scoped read once the three realms
        # ship. Leading-column ``realm`` index for ``WHERE realm IN (...)``,
        # plus a composite ``(realm, sensitivity)`` so the intersection filter
        # (allowed realms AND sensitivity ≤ ceiling) is a single seek.
        Index("ix_memories_realm", "realm"),
        Index("ix_memories_realm_sensitivity", "realm", "sensitivity"),
        # v2.4.21: every read surface now carries ``status <> 'staged'``.
        # A partial index on the staged rows only is the right shape —
        # the staging pen is meant to hold tens of rows, not thousands,
        # so ``memee stage list`` becomes a seek while the hot path
        # (active reads) keeps using the existing indexes untouched.
        Index(
            "ix_memories_staged",
            "status",
            sqlite_where=sa_text("status = 'staged'"),
            postgresql_where=sa_text("status = 'staged'"),
        ),
        # v2.3.3: partial index for Layer 0.5 (authoritative / pinned)
        # selection. Mirrors the index `_bootstrap_memory_is_authoritative`
        # and the alembic migration `8f3a52c1d4e7` both declare, so a
        # fresh DB from `Base.metadata.create_all()` matches the upgrade
        # path. Without this, Layer 0.5's
        # `WHERE is_authoritative=True` scans the whole table on fresh
        # installs.
        Index(
            "ix_memories_authoritative",
            "is_authoritative",
            sqlite_where=sa_text("is_authoritative = 1"),
            postgresql_where=sa_text("is_authoritative IS TRUE"),
        ),
        CheckConstraint("confidence_score >= 0.0 AND confidence_score <= 1.0"),
    )


class ProjectMemory(Base):
    __tablename__ = "project_memories"

    project_id = Column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    memory_id = Column(
        String(36), ForeignKey("memories.id", ondelete="CASCADE"), primary_key=True
    )
    relevance_score = Column(Float, default=1.0)
    applied = Column(Boolean, default=False)
    applied_at = Column(DateTime)
    outcome = Column(String(20))
    outcome_notes = Column(Text)

    # Evidence ledger for "mistake avoided" claims. Without a concrete
    # reference (diff, failing test, review comment, PR URL, or explicit
    # agent feedback) we will NOT count an outcome as a real avoidance —
    # only as "warning was shown / acknowledged". See engine/impact.py.
    outcome_evidence_type = Column(String(20))  # diff|test_failure|review_comment|pr_url|agent_feedback|NULL
    outcome_evidence_ref = Column(Text)         # the actual reference string

    project = relationship("Project", back_populates="memories")
    memory = relationship("Memory", back_populates="projects")


class MemoryConnection(Base):
    """Directed edge between two memories.

    relationship_type values currently emitted by ``dream.py``:
      * ``contradicts`` (R7) — pattern ↔ anti_pattern with overlapping intent
      * ``supports`` (R7) — pattern → pattern with shared tags + maturity
      * ``related_to`` (R7) — generic loose link
      * ``depends_on`` (R9) — source requires target as a prerequisite
      * ``supersedes`` (R9) — source replaces target (target should be skipped
        in briefing once present, optionally pending review for deprecation)

    ``expires_at`` (R9) lets supersession/dependency edges be time-bounded.
    NULL means the edge has no scheduled expiry. The lifecycle nightly
    sweeps tombstone-expire any edge whose ``expires_at`` has passed.
    """
    __tablename__ = "memory_connections"

    source_id = Column(
        String(36), ForeignKey("memories.id", ondelete="CASCADE"), primary_key=True
    )
    target_id = Column(
        String(36), ForeignKey("memories.id", ondelete="CASCADE"), primary_key=True
    )
    relationship_type = Column(String(50), nullable=False)
    strength = Column(Float, default=0.5)
    created_at = Column(DateTime, default=utcnow)
    expires_at = Column(DateTime)

    __table_args__ = (
        # Briefing fans out from a candidate to its predecessors via target_id.
        # Lifecycle scans CANON dependents via source_id. Both paths benefit
        # from a leading-column index on the lookup key + the edge type so
        # the WHERE on relationship_type is a covered seek.
        Index(
            "ix_memory_connections_target_type",
            "target_id",
            "relationship_type",
        ),
        Index(
            "ix_memory_connections_source_type",
            "source_id",
            "relationship_type",
        ),
    )


class MemoryValidation(Base):
    __tablename__ = "memory_validations"

    id = Column(String(36), primary_key=True, default=new_id)
    memory_id = Column(
        String(36), ForeignKey("memories.id", ondelete="CASCADE"), nullable=False
    )
    project_id = Column(String(36), ForeignKey("projects.id", ondelete="CASCADE"))
    validated = Column(Boolean, nullable=False)
    evidence = Column(Text)
    validator_model = Column(String(100))  # Which model validated
    context = Column(JSON, default=dict)
    created_at = Column(DateTime, default=utcnow)

    memory = relationship("Memory", back_populates="validations")

    __table_args__ = (
        # R10 db audit: /timeline endpoint orders by created_at over the full
        # validation history. Without this index SQLite uses a TEMP B-TREE
        # FOR ORDER BY on every dashboard hit.
        Index("ix_memory_validations_created_at", "created_at"),
    )


class MemoryRevision(Base):
    """One superseded state of a memory's body. Written by the engine, never
    by a callsite (see ``memee.storage.revisions``).

    A memory is not a static fact — it gets merged into, edited by the
    Memory Tool adapter, rewritten by a future dream pass. Before v2.4.21
    every one of those overwrote the previous text and the old wording was
    gone; the audit log proved *that* a body changed (sha256 before/after)
    but could never show *what* it said. This table is the what.

    Row semantics:

      * ``rev = 0`` is the memory as first recorded (``change_kind =
        "create"``), written when the INSERT is flushed.
      * ``rev = N > 0`` is the state that change N replaced — i.e. the
        title/content/summary as they were immediately *before* the edit
        that produced revision N's ``changed_at``.

    So the full timeline of a memory's body is
    ``[rev0, rev1, … revN] + (current row in ``memories``)``, and
    ``memee diff <hash>`` is the unified diff between the newest revision
    and the live row. rev 0 and rev 1 hold the same bytes for a memory
    that has been edited exactly once — that redundancy is deliberate:
    it keeps "rev 0 is the birth state" true even after retention
    (``MEMEE_MAX_REVISIONS``, default 20) has evicted the oldest rows.

    ``ON DELETE CASCADE`` on ``memory_id``: ``memee forget --purge`` must
    take the history with the body — leaving old wording behind would
    defeat the entire point of a purge. The audit tombstone survives
    (``audit_events.memory_id`` carries no FK, by design).
    """
    __tablename__ = "memory_revisions"

    id = Column(String(36), primary_key=True, default=new_id)
    memory_id = Column(
        String(36), ForeignKey("memories.id", ondelete="CASCADE"), nullable=False
    )
    # Per-memory sequence number, dense at write time but not after
    # retention prunes the oldest rows. Order by ``rev``, never assume
    # ``rev == index``.
    rev = Column(Integer, nullable=False, default=0)
    title = Column(String(500))
    content = Column(Text)
    summary = Column(Text)
    changed_at = Column(DateTime, default=utcnow, nullable=False)
    # Provenance of the change, resolved the same way the audit log
    # resolves an actor: explicit → MEMEE_AGENT → the row's own
    # source_agent → "unknown".
    changed_by = Column(String(255))
    # create | edit | merge | split | stage_commit | stage_drop | …
    # Not an enum on the column: a plugin should be able to name its own
    # kind of change without a migration.
    change_kind = Column(String(40), nullable=False, default="edit")

    memory = relationship("Memory", back_populates="revisions")

    __table_args__ = (
        UniqueConstraint("memory_id", "rev", name="uq_memory_revision_rev"),
        Index("ix_memory_revisions_memory", "memory_id", "rev"),
        Index("ix_memory_revisions_changed_at", "changed_at"),
    )


# ── Specialized Memory Types ──


class Decision(Base):
    __tablename__ = "decisions"

    memory_id = Column(
        String(36), ForeignKey("memories.id", ondelete="CASCADE"), primary_key=True
    )
    chosen = Column(Text, nullable=False)
    alternatives = Column(JSON, default=list)
    criteria = Column(JSON, default=list)
    outcome = Column(Text)
    outcome_date = Column(DateTime)
    reversible = Column(Boolean, default=True)
    decision_date = Column(DateTime, nullable=False, default=utcnow)

    memory = relationship("Memory", back_populates="decision")


class AntiPattern(Base):
    __tablename__ = "anti_patterns"

    memory_id = Column(
        String(36), ForeignKey("memories.id", ondelete="CASCADE"), primary_key=True
    )
    severity = Column(String(20), nullable=False, default=Severity.MEDIUM.value)
    trigger = Column(Text, nullable=False)
    consequence = Column(Text, nullable=False)
    alternative = Column(Text)
    detection = Column(Text)
    occurrences = Column(Integer, default=1)

    memory = relationship("Memory", back_populates="anti_pattern")

    __table_args__ = (
        # R10 db audit: briefing critical-AP scan (router.smart_briefing
        # filters severity == 'critical') was a full SCAN. Index on severity
        # so ``WHERE severity = 'critical'`` becomes a SEARCH.
        Index("ix_anti_patterns_severity", "severity"),
    )


# ── Autoresearch Tracking — REMOVED in v2.0.0 ──
# ``ResearchExperiment`` + ``ResearchIteration`` and the ``ResearchStatus``
# enum lived here. The schema is dropped via the alembic migration that
# accompanies this commit; ``init_db`` no longer creates the tables.


# ── Analytics ──


class MemoryTag(Base):
    """Normalized tag index for fast propagation/predictive lookups."""
    __tablename__ = "memory_tags"

    memory_id = Column(
        String(36), ForeignKey("memories.id", ondelete="CASCADE"), primary_key=True
    )
    tag = Column(String(100), primary_key=True)

    __table_args__ = (
        Index("ix_memory_tags_tag", "tag"),
    )


class ProjectTag(Base):
    """Normalized tag index for projects (stack + tags combined)."""
    __tablename__ = "project_tags"

    project_id = Column(
        String(36), ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True
    )
    tag = Column(String(100), primary_key=True)

    __table_args__ = (
        Index("ix_project_tags_tag", "tag"),
    )


class SearchEvent(Base):
    """Retrieval telemetry: one row per ``search_memories`` call.

    The ``accepted_memory_id`` column is nullable — it is left blank at
    record-time and later filled in by ``search_feedback`` (MCP tool) or
    ``memee feedback`` (CLI) when the caller signals "I used this result".

    ``position_of_accepted`` is also nullable. The recorder can't know which
    result the caller will end up picking, so the acceptance helper stamps
    both the id and its 0-based position in the returned list. Events with
    a non-null ``accepted_memory_id`` but a null ``position_of_accepted``
    are treated as "accepted but position unknown" — they count toward
    ``accepted_memory_rate`` but not toward ``hit@3``.

    R9 LTR fields:
      * ``ranker_version`` — string identifying the ranker that produced
        this row's order (e.g. ``rrf_v1``, ``ltr_v1``). Lets analytics
        slice hit@k by ranker for A/B comparison.
      * ``ranker_model_id`` — FK-like reference to ``ltr_models.id`` when
        an LTR model was used. NULL when only the heuristic stack ran.
    """
    __tablename__ = "search_events"

    id = Column(String(36), primary_key=True, default=new_id)
    query_text = Column(Text, nullable=False)
    position_of_accepted = Column(Integer)       # 0-based, nullable
    returned_count = Column(Integer, nullable=False, default=0)
    top_memory_id = Column(String(36))           # id of the #1 hit (nullable if empty results)
    latency_ms = Column(Float, nullable=False, default=0.0)
    accepted_memory_id = Column(String(36))      # filled in by feedback helper
    ranker_version = Column(String(40), default="rrf_v1")
    ranker_model_id = Column(String(36))
    # Which agent issued the search (provenance.current_agent), so adoption can
    # be measured per agent — "does Codex actually use the memory?". Nullable;
    # legacy rows and unlabelled callers read as unknown.
    actor_agent = Column(String(120))
    # Which conversation issued this read (provenance.current_session), so a
    # Stop hook can find the briefings its OWN session was shown and learn
    # from the outcome. Nullable: harnesses that export no session id fall
    # back to a time window (see engine/outcome.py).
    session_id = Column(String(255))
    # Implicit outcome learning ran against this event. Set once, never
    # cleared — it is the "learn at most once per briefing" marker that keeps
    # a re-fired Stop hook from crediting the same memories twice.
    outcome_learned_at = Column(DateTime)
    created_at = Column(DateTime, default=utcnow, nullable=False)

    __table_args__ = (
        Index("ix_search_events_created_at", "created_at"),
        Index("ix_search_events_accepted", "accepted_memory_id"),
        Index("ix_search_events_ranker", "ranker_version"),
        # The per-prompt hook's "already shown to this session" lookup
        # (engine.brief_trim.seen_refs) runs on every prompt.
        Index("ix_search_events_session_created", "session_id", "created_at"),
    )


class SearchRankingSnapshot(Base):
    """R9 hard-negative mining (#4): per-(event, candidate) feature row.

    At search time we persist the ranking features for the top-N candidates
    so the LTR retraining job can later mine pairs of (rejected_top,
    accepted_lower) without recomputing features from a possibly-mutated
    Memory state.

    Stored columns are deliberately scalar — JSON would be cheaper to read
    but a flat row plays well with pandas/lightgbm and makes column-wise
    drift analysis (e.g. "rrf_score distribution shifted between v1 and
    v2") a single SELECT.
    """
    __tablename__ = "search_ranking_snapshots"

    id = Column(String(36), primary_key=True, default=new_id)
    event_id = Column(
        String(36),
        ForeignKey("search_events.id", ondelete="CASCADE"),
        nullable=False,
    )
    memory_id = Column(String(36), nullable=False)
    rank = Column(Integer, nullable=False)        # 0-based position in returned list
    bm25_score = Column(Float, default=0.0)
    bm25_rank = Column(Integer)
    vector_score = Column(Float, default=0.0)
    vector_rank = Column(Integer)
    rrf_score = Column(Float, default=0.0)
    tag_score = Column(Float, default=0.0)
    confidence_boost = Column(Float, default=0.0)
    title_phrase_match = Column(Boolean, default=False)
    intent_multiplier = Column(Float, default=1.0)
    # Memory snapshot at search time (used by trainer to detect drift).
    memory_confidence = Column(Float)
    memory_maturity = Column(String(20))
    memory_type = Column(String(20))
    memory_validation_count = Column(Integer)
    created_at = Column(DateTime, default=utcnow, nullable=False)

    __table_args__ = (
        Index("ix_ranking_snapshots_event", "event_id"),
        Index("ix_ranking_snapshots_memory", "memory_id"),
    )


class BriefingBullet(Base):
    """One bullet a briefing actually rendered, tagged with its router layer.

    ``SearchRankingSnapshot`` cannot answer "which layer earns its tokens":
    it records only the task-routed (Layer 1) memories — by design, since
    outcome learning must never credit an always-on layer — and it carries no
    layer tag. This table is the complete, read-only ledger of what an
    injection contained: every rendered bullet (critical, pinned, context
    pointer, re-check, conscience, routed, staging line), its layer, and its
    approximate token cost. Nothing but ``memee adoption --layers`` reads it,
    and the session dedupe in ``memee brief``.

    ``memory_id`` is NULL for lines that are not memories (``[ctx:…]``
    pointers, the staging-backlog line); ``ref`` holds the short hash /
    handle as rendered either way.
    """
    __tablename__ = "briefing_bullets"

    id = Column(String(36), primary_key=True, default=new_id)
    event_id = Column(
        String(36),
        ForeignKey("search_events.id", ondelete="CASCADE"),
        nullable=False,
    )
    memory_id = Column(String(36))
    ref = Column(String(40))
    layer = Column(String(12), nullable=False)
    rank = Column(Integer, nullable=False, default=0)
    tokens = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=utcnow, nullable=False)

    __table_args__ = (
        Index("ix_briefing_bullets_event", "event_id"),
        Index("ix_briefing_bullets_memory", "memory_id"),
        Index("ix_briefing_bullets_layer", "layer"),
    )


class AgentSession(Base):
    """One agent conversation, across whichever client it ran in.

    Context blobs hang off this so "what was I doing" survives the
    process that was doing it. Deliberately thin: no confidence, no
    maturity, no quality score — a session is bookkeeping, not
    knowledge.

    ``id`` is the *external* session id when one is known
    (``MEMEE_SESSION``, ``CLAUDE_SESSION_ID``, the MCP transport's own
    id) so a second write from the same conversation lands on the same
    row; a uuid4 is generated when the caller has no id to offer. Hence
    String(255) rather than the String(36) the uuid tables use — an
    external id is whatever the harness says it is.
    """
    __tablename__ = "agent_sessions"

    id = Column(String(255), primary_key=True, default=new_id)
    source_agent = Column(String(255))    # who wrote — "claude-code", "cli"
    source_client = Column(String(255))   # which client reported it (MCP clientInfo)
    project = Column(Text)                # absolute project path, or "" for global
    started_at = Column(DateTime, default=utcnow)
    last_seen_at = Column(DateTime, default=utcnow)
    status = Column(String(20), nullable=False, default="open")  # open|closed

    contexts = relationship(
        "ContextBlob",
        back_populates="session",
        passive_deletes=True,
    )

    __table_args__ = (
        Index("ix_agent_sessions_status", "status"),
        Index("ix_agent_sessions_last_seen", "last_seen_at"),
    )


class ContextBlob(Base):
    """Work in progress, parked where the next session can find it.

    This is NOT a Memory. The quality gate exists to keep half-formed
    notes out of the knowledge base — it rejects "todo", "tbd",
    "meeting notes" on purpose — and that rejection is correct. But the
    thing it rejects is exactly what an interrupted task needs to hand
    to its successor, so that content gets its own store: a plain blob,
    no confidence, no maturity, no dedup, no propagation. Nothing here
    ever ages into canon; a blob is either ``open`` (still relevant) or
    ``resolved`` (the work landed).

    The router surfaces open blobs as pointers only — title, age, id —
    so a stale handoff costs a briefing line, not a paragraph.
    """
    __tablename__ = "context_blobs"

    id = Column(String(36), primary_key=True, default=new_id)
    # Brain namespace — same contract as ``Memory.brain_id`` / ``Episode``:
    # nullable so a legacy row reads as the default brain, defaults to the active
    # brain at insert. A handoff written under one brain must not be visible
    # under another (a brain can be a different tenant on a shared DB).
    brain_id = Column(String(36), ForeignKey("brains.id"), default=current_brain_id)
    # ON DELETE SET NULL: closing out a session must not shred the notes
    # it parked. A blob outlives its session.
    session_id = Column(
        String(255), ForeignKey("agent_sessions.id", ondelete="SET NULL")
    )
    project = Column(Text)
    title = Column(String(500), nullable=False)
    content = Column(Text, nullable=False)
    status = Column(String(20), nullable=False, default="open")  # open|resolved
    source_agent = Column(String(255))
    # Why this blob left the open list: "superseded by [ctx:abcd1234]" (a
    # newer blob in the same thread landed — see engine/context_store's
    # write-time auto-supersede and `memee context prune`) or "aged out
    # (open >14d)". NULL for a manual `memee context resolve` with no
    # reason given, and for every row that predates this column.
    resolved_reason = Column(Text)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    session = relationship("AgentSession", back_populates="contexts")

    __table_args__ = (
        # The router's "Open contexts" block filters status + project on
        # every briefing; the composite makes that a seek.
        Index("ix_context_blobs_status_project", "status", "project"),
        Index("ix_context_blobs_updated", "updated_at"),
    )


class SessionLearnQueue(Base):
    """One finished session, queued for LLM-based lesson extraction.

    ``memee learn --transcript-stdin`` (the SessionEnd hook) mines a
    transcript with regex heuristics — cheap, synchronous, safe inside a
    15s hook timeout. Those heuristics catch corrections and explicit
    ``memee:`` markers well, but miss the *substance* of a session: a
    decision made, a gotcha discovered, a fact about the user's setup —
    anything that wasn't phrased as a correction. Extracting that needs an
    LLM, and a local LLM (a GPU job queue can hold it down for minutes,
    "Server disconnected" is normal, not an error) has no business running
    inside a hook's timeout.

    So the hook only enqueues a row here — cheap, always succeeds, never
    calls out — and a separate worker (``memee learn --drain``) drains the
    queue whenever it runs next, condenses the transcript, calls the LLM,
    and stages whatever survives the quality gate. Nothing here is a
    Memory: like ``ContextBlob`` and ``Episode`` this is bookkeeping, not
    knowledge — the knowledge it produces lands in ``memories`` with
    ``status='staged'``.

    One row per session id (enforced in application code, not a DB
    constraint — see ``engine.session_llm.enqueue_session``): re-enqueuing
    an already-queued/-done/-failed session is a no-op, so a hook that
    fires twice on the same transcript never duplicates work.
    """
    __tablename__ = "session_learn_queue"

    id = Column(String(36), primary_key=True, default=new_id)
    # Brain namespace — same contract as every other queue/store table here:
    # nullable so a legacy row reads as the default brain.
    brain_id = Column(String(36), ForeignKey("brains.id"), default=current_brain_id)
    session_id = Column(String(255), nullable=False)
    transcript_path = Column(Text, nullable=False)
    cwd = Column(Text)
    project = Column(Text)
    agent = Column(String(255))
    # pending | done | failed — see engine.session_llm for the state machine.
    status = Column(String(20), nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    # Backoff: a row is only picked up once ``now >= next_attempt_at`` (or
    # the column is NULL, the fresh-row case). Set on every retryable
    # failure (endpoint down/timeout) so a persistently-unreachable local
    # model doesn't turn every drain into a busy-wait against it.
    next_attempt_at = Column(DateTime)
    last_error = Column(Text)
    items_recorded = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    __table_args__ = (
        # The worker's claim query: oldest pending row that is due.
        Index("ix_session_learn_queue_status_next", "status", "next_attempt_at"),
        Index("ix_session_learn_queue_session", "session_id"),
    )


class Episode(Base):
    """Episodic memory — *what happened, when, and why* (F2, personal layer).

    A ``Memory`` is distilled knowledge ("always pool DB connections"); a
    ``ContextBlob`` is work still in flight ("half-done migration, next step
    …"). Neither captures the third thing a personal memory hub has to
    remember: the *events* of a life and a workday. "Honza was looking for a
    hotel in Prague on the 12th", "shipped the Cola campaign, client happy" —
    a time-ordered record of episodes, separate from the lessons eventually
    distilled out of them.

    Deliberately its own store, like ``ContextBlob``: no confidence, no
    maturity, no quality gate, no dedup, no propagation. An episode never
    ages into canon. It can *point* at the knowledge it produced — ``refs``
    holds ``[{"type": "memory"|"context"|"commit"|…, "id": "…"}]`` links to a
    Memory / ContextBlob / commit — but the episode itself is just the record
    that the thing happened.

    Realm defaults to ``personal`` (most episodes are personal or per-project
    life/work events), the opposite of ``Memory``'s ``professional`` default;
    the sensitivity axis and the hard blocklist apply exactly as they do to a
    memory. Brain-scoped like everything else. Retention: episodes older than
    ``MEMEE_EPISODE_TTL_DAYS`` (default 180) are *archived* (``status`` flips
    to ``archived``), never deleted — a life's timeline is not garbage to
    collect, just to fold away.
    """
    __tablename__ = "episodes"

    id = Column(String(36), primary_key=True, default=new_id)
    # Brain namespace — same contract as ``Memory.brain_id``: nullable so a
    # raw insert / legacy row reads as the default brain, Python-side default
    # resolves the active brain at INSERT time.
    brain_id = Column(String(36), ForeignKey("brains.id"), default=current_brain_id)

    # F1 privacy axes. Realm defaults to ``personal`` here (episodes are
    # mostly personal / per-project events) — the inverse of Memory's
    # professional default. Sensitivity defaults to the safe ``internal``
    # floor; the write path classifies it from the content (PII cascade).
    realm = Column(
        String(20),
        nullable=False,
        default="personal",
        server_default=sa_text("'personal'"),
    )
    sensitivity = Column(
        String(20),
        nullable=False,
        default="internal",
        server_default=sa_text("'internal'"),
    )

    title = Column(String(500), nullable=False)
    summary = Column(Text)
    detail = Column(Text)
    project = Column(Text)                 # nullable — a personal episode has none
    actor = Column(String(255))            # who/what did it (source_agent / a person)
    outcome = Column(Text)                 # how it turned out, nullable

    # Cross-references to the knowledge / work / code an episode touched:
    # ``[{"type": "memory", "id": "<uuid>"}, {"type": "commit", "id": "<sha>"}]``
    refs = Column(JSON, default=list)

    # active | archived. Archived episodes stay readable (a timeline is
    # history), they just drop out of the default ``timeline`` view.
    status = Column(
        String(20),
        nullable=False,
        default="active",
        server_default=sa_text("'active'"),
    )

    occurred_at = Column(DateTime, default=utcnow)  # when it happened
    created_at = Column(DateTime, default=utcnow)   # when it was recorded

    __table_args__ = (
        # The timeline reads newest-first within a brain; the archive sweep
        # scans oldest-first within a brain. A leading-brain composite on
        # occurred_at serves both.
        Index("ix_episodes_brain_occurred", "brain_id", "occurred_at"),
        # Realm-scoped timeline reads ("just my personal episodes").
        Index("ix_episodes_brain_realm", "brain_id", "realm"),
    )


class ProfileFact(Base):
    """The editable user profile — named 'topics' about the user (F2).

    Claude Memory lets a user keep editable topics ("about me", "coding
    preferences", "communication style") that are always in scope. This is
    Memee's equivalent: a small, per-brain collection of named facts the user
    owns and edits directly. It is intentionally *not* a ``Memory`` —

      * it is keyed by a unique ``topic`` per brain (``set_fact`` upserts by
        topic), not by an opaque id + similarity dedup;
      * it carries no confidence / maturity / quality score — a profile fact
        is true because the user said so, not because it matured through
        cross-project validation;
      * it is always the personal realm by construction, so the table needs
        no realm column.

    ``pinned`` facts are the ones the user wants injected into every briefing
    ("call me Tom", "prefer Czech", "senior Python/Swift"). ``pinned_facts``
    surfaces them; the briefing renders them in an "About you" block. Secrets
    and identity documents are rejected at write time (hard blocklist); other
    PII (an email, a phone number) is legitimately part of a profile and kept.
    """
    __tablename__ = "profile_facts"

    id = Column(String(36), primary_key=True, default=new_id)
    brain_id = Column(String(36), ForeignKey("brains.id"), default=current_brain_id)
    topic = Column(String(200), nullable=False)
    content = Column(Text, nullable=False)
    # Pinned facts are always surfaced in the briefing (opt-in injection —
    # the per-fact equivalent of the personal-realm sharing switch).
    pinned = Column(
        Boolean, nullable=False, default=False, server_default=sa_text("0")
    )
    source = Column(String(255))           # who set it: "cli", "claude-code", …
    # Project name this fact is about; NULL = about the user everywhere. Only
    # unscoped facts go into the persona every model reads.
    project = Column(String(200))
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    __table_args__ = (
        # One row per (brain, topic): set_fact overwrites the topic in place.
        UniqueConstraint("brain_id", "topic", name="uq_profile_brain_topic"),
        Index("ix_profile_facts_brain", "brain_id"),
        # Pinned lookup for the briefing is a per-brain seek on the flag.
        Index("ix_profile_facts_pinned", "brain_id", "pinned"),
    )


class AuditEvent(Base):
    """Append-only record of who changed what, and when.

    One row per write that matters: a memory recorded, validated,
    invalidated, promoted, deprecated, purged; a context blob written.
    Never updated, never deleted by Memee itself.

    ``memory_id`` deliberately carries NO foreign key. A purge tombstone
    has to outlive the row it describes — that is the entire point of
    writing it — and an FK would either cascade the tombstone away or
    block the delete.

    ``before_hash`` / ``after_hash`` are sha256 of the memory *content*
    at each side of the event. They let an auditor prove a body did or
    did not change without Memee retaining the body: after a purge, the
    hash is all that is left, and that is intentional.
    """
    __tablename__ = "audit_events"

    id = Column(String(36), primary_key=True, default=new_id)
    ts = Column(DateTime, default=utcnow, nullable=False)
    actor_agent = Column(String(255))     # MEMEE_AGENT / MCP clientInfo / "cli"
    actor_session = Column(String(255))   # MEMEE_SESSION / CLAUDE_SESSION_ID
    client = Column(String(255))          # MCP client name when known
    memory_id = Column(String(36))        # nullable — context events have none
    action = Column(String(40), nullable=False)
    before_hash = Column(String(64))
    after_hash = Column(String(64))

    __table_args__ = (
        Index("ix_audit_events_ts", "ts"),
        Index("ix_audit_events_memory", "memory_id"),
        Index("ix_audit_events_action", "action"),
    )


class BehavioralEvidence(Base):
    """One piece of fractional, behaviour-derived evidence about a memory.

    Written only by ``engine/behavioral.py``. The ledger is what makes the
    guards checkable: once per memory per project per day, a per-day weight
    cap, the cap on implicit weight relative to explicit evidence, and the
    breadth test (distinct projects / distinct sessions on distinct days)
    that promotion beyond ``tested`` requires. ``polarity`` is ``support`` or
    ``contra``; ``weight`` is the amount actually added to α or β (after the
    cross-project / cross-model bonuses and any cap clipping).

    ``project_key`` is the Project id when the project is registered, else
    the resolved path, else ``""`` (unknown — counts for no project breadth).
    """
    __tablename__ = "behavioral_evidence"

    id = Column(String(36), primary_key=True, default=new_id)
    memory_id = Column(
        String(36), ForeignKey("memories.id", ondelete="CASCADE"), nullable=False
    )
    polarity = Column(String(10), nullable=False)
    source = Column(String(40), nullable=False)
    weight = Column(Float, nullable=False, default=0.0)
    project_key = Column(String(512), nullable=False, default="")
    session_key = Column(String(255), nullable=False, default="")
    model_family = Column(String(40), nullable=False, default="")
    day = Column(String(10), nullable=False)
    created_at = Column(DateTime, default=utcnow)

    __table_args__ = (
        Index("ix_behavioral_evidence_memory", "memory_id"),
        Index("ix_behavioral_evidence_day", "day"),
    )


class InsightEvent(Base):
    """What the operator already answered when ``memee insight`` spoke.

    The insight brief is derived state — it is recomputed from the memories
    every time, so an item disappears on its own the moment its underlying
    condition is gone (the contradiction resolved, the failing lesson retired).
    That auto-resolve covers "it got fixed". It does not cover "I know, stop
    telling me", and without that second channel the same three bullets are
    read out every morning until someone acts.

    One row per acknowledgement or snooze, keyed by the item's stable
    ``section:ref`` key. ``ack`` hides an item for good; ``snoozed`` hides it
    until ``until``. Nothing here creates an insight — the brief still has to
    generate the item before this table can hide it.

    ``memory_id`` deliberately carries NO foreign key, for the same reason
    ``AuditEvent.memory_id`` doesn't: acking an item and then purging the
    memory behind it must not fail, and the ack is still a true statement
    about what the operator saw.
    """
    __tablename__ = "insight_events"

    id = Column(String(36), primary_key=True, default=new_id)
    # Brain namespace — same contract as ``ContextBlob`` / ``Episode``: nullable
    # so a legacy row reads as the default brain, defaults to the active brain
    # at insert. An ack in one brain must not silence another brain's brief.
    brain_id = Column(String(36), ForeignKey("brains.id"), default=current_brain_id)
    key = Column(String(500), nullable=False)   # "<section>:<ref|headline>"
    memory_id = Column(String(36))              # nullable — themes have no ref
    status = Column(String(20), nullable=False, default="shown")  # ack|snoozed|shown
    until = Column(DateTime)                    # snoozed: hidden until this
    created_at = Column(DateTime, default=utcnow)

    __table_args__ = (
        # Every brief reads this table once, filtered by key + status.
        Index("ix_insight_events_key", "key"),
        Index("ix_insight_events_status", "status"),
    )


class InterviewQuestion(Base):
    """One short question Memee asked the operator — and what came back.

    "Memee interviews you" is the growth loop's other direction: instead of
    only mining what an agent happened to say, Memee occasionally asks the one
    question whose answer it cannot derive. The feature is worth nothing if it
    nags, so the *state* is the feature: this table is what makes the
    non-intrusion contract enforceable rather than aspirational.

    * ``asked_at`` is what caps the rate — at most
      ``MEMEE_INTERVIEW_MAX_PER_DAY`` (default 1) new questions a day.
    * ``status='skipped'`` is permanent: that exact question is never asked
      again.
    * ``status='snoozed'`` + ``until`` is "later" — the default when the
      operator just presses Enter.
    * ``status='answered'`` closes it, and ``answered_memory_id`` points at
      whatever the answer became (a decision, usually).

    ``key`` is the stable identity of the *question*, not of the row
    (``theme:pytest``, ``contradiction:<id-a>:<id-b>``, ``still_true:<id>``),
    so a skip survives the signal being recomputed tomorrow. Brain-scoped like
    ``insight_events``: a question silenced in one brain must not be silenced
    in another. ``memory_ref`` / ``answered_memory_id`` carry no foreign key
    for the same reason ``AuditEvent.memory_id`` doesn't — a purge of the
    memory must not fail because Memee once asked about it.
    """
    __tablename__ = "interview_questions"

    id = Column(String(36), primary_key=True, default=new_id)
    brain_id = Column(String(36), ForeignKey("brains.id"), default=current_brain_id)
    key = Column(String(500), nullable=False)      # stable question identity
    question = Column(Text, nullable=False)        # exactly what was asked
    kind = Column(String(30), nullable=False)      # contradiction|theme|still_true
    memory_ref = Column(String(36))                # subject, when there is one
    status = Column(String(20), nullable=False, default="asked")
    until = Column(DateTime)                       # snoozed: hidden until this
    asked_at = Column(DateTime, default=utcnow)
    answered_at = Column(DateTime)
    answered_memory_id = Column(String(36))        # what the answer became

    __table_args__ = (
        Index("ix_interview_questions_key", "key"),
        Index("ix_interview_questions_status", "status"),
    )


class DedupJudgement(Base):
    """Cached local-LLM verdict for one pair in the semantic-dedup grey band.

    Fixed-threshold cosine dedup (write-time and the nightly
    ``dream._semantic_dedup_pass``) is precise at the extremes — clearly the
    same fact above ~0.92, clearly unrelated below ~0.70 — but the band in
    between holds BOTH genuine cross-language/paraphrase duplicates AND
    unrelated facts that merely embedded near each other (lowering the fixed
    threshold to catch the former also caught the latter). ``engine.
    dedup_judge`` asks a local LLM to resolve that band per pair,
    language-independent, for both memories and profile facts.

    A pair is judged at most once: a ``"different"`` verdict must be cached
    or the same ambiguous pair gets re-asked every night the local model
    happens to be up (a shared GPU box may stop its model server for another
    job, so "asked, got no answer" and "asked, answered
    different" are deliberately distinct — only the second is cached). A
    ``"same"`` verdict is also cached so a dry-run preview and a later
    ``--apply`` agree without asking twice.

    ``kind`` distinguishes the id space (``"memory"`` → ``Memory.id``,
    ``"profile"`` → ``ProfileFact.id``) since both share this one cache.
    ``id_a``/``id_b`` are stored in a canonical (lexically sorted) order so
    the pair (A, B) and (B, A) hit the same row. No foreign key on either id
    — like ``AuditEvent.memory_id``, a judgement must survive the memory or
    fact it was about being merged, deprecated or deleted.
    """
    __tablename__ = "dedup_judgements"

    id = Column(String(36), primary_key=True, default=new_id)
    brain_id = Column(String(36), ForeignKey("brains.id"), default=current_brain_id)
    kind = Column(String(20), nullable=False)   # "memory" | "profile"
    id_a = Column(String(36), nullable=False)   # lexically <= id_b
    id_b = Column(String(36), nullable=False)
    verdict = Column(String(20), nullable=False)  # "same" | "different"
    score = Column(Float, default=0.0)          # the cosine/lexical score that triggered the ask
    created_at = Column(DateTime, default=utcnow)

    __table_args__ = (
        Index("ix_dedup_judgements_pair", "kind", "id_a", "id_b"),
    )


class LTRModel(Base):
    """R9 LTR (#3): trained ranker registry.

    Memee can hold multiple ranker versions. ``status`` is the rollout flag:
      * ``candidate`` — trained, not yet serving traffic
      * ``canary`` — serving a fraction of traffic via env-var hash
      * ``production`` — current default ranker
      * ``deprecated`` — superseded by a newer model
    """
    __tablename__ = "ltr_models"

    id = Column(String(36), primary_key=True, default=new_id)
    version = Column(String(40), nullable=False, unique=True)
    path = Column(Text, nullable=False)
    status = Column(String(20), nullable=False, default="candidate")
    eval_ndcg_at_10 = Column(Float)
    eval_recall_at_5 = Column(Float)
    eval_mrr = Column(Float)
    training_event_count = Column(Integer)
    created_at = Column(DateTime, default=utcnow, nullable=False)
    activated_at = Column(DateTime)
    notes = Column(Text)


# ``LearningSnapshot`` was the dashboard's time-series feed. Removed in
# v2.0.0 along with the dashboard and its ``/snapshots`` endpoint. The
# alembic migration drops ``learning_snapshots``.


# ── Default-brain seeding ──
#
# The default brain must exist the instant the ``brains`` table does:
# ``Memory.brain_id`` defaults to ``DEFAULT_BRAIN_ID`` and FK enforcement
# (``PRAGMA foreign_keys=ON`` on SQLite, native on Postgres) would otherwise
# reject the very first memory written on a fresh schema. Seeding on
# ``after_create`` covers every path that builds the schema — ``init_db``,
# ``Base.metadata.create_all`` in a test, an alembic run — without each
# having to remember to insert it. Dialect-agnostic ``INSERT … WHERE NOT
# EXISTS`` keeps it idempotent.
@event.listens_for(Memory, "before_insert")
@event.listens_for(Memory, "before_update")
def _date_retirement(mapper, connection, memory) -> None:
    """A deprecated memory always has ``deprecated_at``: half of the readers
    filter on the date, and merges used to set only the maturity."""
    if memory.maturity == MaturityLevel.DEPRECATED.value and memory.deprecated_at is None:
        memory.deprecated_at = utcnow()


@event.listens_for(Brain.__table__, "after_create")
def _seed_default_brain(target, connection, **kw):  # noqa: ANN001
    connection.execute(
        sa_text(
            "INSERT INTO brains (id, name, slug, created_at) "
            "SELECT :id, :name, :slug, :ts "
            "WHERE NOT EXISTS (SELECT 1 FROM brains WHERE id = :id)"
        ),
        {
            "id": DEFAULT_BRAIN_ID,
            "name": DEFAULT_BRAIN_NAME,
            "slug": DEFAULT_BRAIN_ID,
            "ts": utcnow(),
        },
    )


def fresh_context(session, memory_id: str) -> dict:
    """``context`` as it is in the database now. A pass that waited for a model
    must add to this, not to what it read before: another process may have
    written in between."""
    ctx = session.query(Memory.context).filter(Memory.id == memory_id).scalar()
    return dict(ctx) if isinstance(ctx, dict) else {}
