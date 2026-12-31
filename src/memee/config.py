"""Memee configuration. All settings overridable via MEMEE_ env vars."""

from pathlib import Path
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    db_path: Path = Path.home() / ".memee" / "memee.db"
    org_name: str = "default"

    # Backend selection (Wave 5.2). When ``MEMEE_DATABASE_URL`` is set and is
    # a ``postgresql://`` (or ``postgresql+psycopg://``) URL, Memee uses that
    # instead of the local SQLite file at ``db_path``. Any other value (or an
    # unset var) keeps the single-file SQLite backend. Postgres unlocks the
    # hosted / multi-writer control-plane deployment (memee-team) without a
    # WAL file; SQLite stays the default for the single-user product.
    database_url: str | None = None

    # Multi-brain namespacing (Wave 5.3). A "brain" is a namespace *above*
    # Project: every read and write is scoped to the active brain, so one
    # engine can hold several isolated memory spaces (e.g. work / personal,
    # or per-client). ``MEMEE_BRAIN`` (or ``--brain``) selects it; the default
    # ``"default"`` brain preserves single-user behaviour — an existing DB
    # with no explicit brain reads and writes entirely within it.
    brain: str = "default"

    # Embeddings (vector search). Config-driven so the model can be swapped
    # without code edits. Default is Qwen3-Embedding-0.6B truncated to 256
    # dims via Matryoshka Representation Learning (MRL): chosen by empirical
    # benchmark (MRR 0.90 on a mixed cs+en corpus vs 0.67 for the previous
    # all-MiniLM-L6-v2 384-dim default — the only model that cleanly separated
    # projects from noise). Apache-2.0. The model is lazy-loaded and optional:
    # if it can't be loaded (not cached, offline, sentence-transformers
    # missing) Memee degrades to BM25-only search. ``Memory.embedding`` is a
    # dimension-agnostic JSON column, so changing the model/dim needs no schema
    # migration — only a re-embed (``memee embed --rebuild``).
    #
    #   MEMEE_EMBED_MODEL — any sentence-transformers model id or local path
    #   MEMEE_EMBED_DIM   — MRL truncation target; when >= the model's native
    #                       dimension no truncation is applied.
    embed_model: str = "Qwen/Qwen3-Embedding-0.6B"
    embed_dim: int = 256

    # Confidence scoring
    validation_weight: float = 0.08
    invalidation_weight: float = 0.12
    cross_project_bonus: float = 1.5
    cross_model_bonus: float = 1.3  # Diversity bonus, not "peer review"
    diminishing_factor: float = 0.95

    # Soft validation (v2.4.11): an explicit `memee cite --confirm` is
    # positive but weak evidence — the agent applied a memory, but unlike a
    # post-task review there's no diff/outcome check behind it. It bumps the
    # Beta posterior's α by this fractional weight (vs 1.0 for a full
    # validation) so confidence rises gently with use, while leaving
    # validation_count / project_count untouched so the validated/canon
    # gates stay reserved for genuine cross-project evidence.
    soft_validation_weight: float = 0.5
    # Weak NEGATIVE evidence per "passed over" (surfaced in a search but the
    # agent accepted a different result). Gentler than a validation — being
    # ignored once is weaker signal than being applied once. ``soft_invalidate``.
    soft_invalidation_weight: float = 0.25

    # Maturity thresholds
    tested_min_applications: int = 1
    validated_min_confidence: float = 0.7
    validated_min_projects: int = 3
    canon_min_confidence: float = 0.85
    canon_min_projects: int = 5
    canon_min_validations: int = 10
    deprecated_max_confidence: float = 0.2
    deprecated_min_applications: int = 3

    # Personal-edition maturity ladder (engine/personal_ladder.py). The org
    # thresholds above are unchanged and still apply in every edition; these
    # add a second way up that a single user can actually climb, used only
    # when ``edition.current_edition() == "personal"``. Breadth is expressed
    # in time and independent sessions instead of projects. ``MEMEE_PERSONAL_*``.
    #
    # validated: >= N independent supporting sessions (behavioural ledger
    # sessions + explicit validations) on >= N distinct days, spanning at
    # least two weeks first-to-last, posterior mean >= the floor, and nothing
    # against it (no invalidation, contra evidence, conflict flag or
    # contest). 5 sessions / 5 days is the behavioural breadth rule already
    # used for the org ladder; the 14-day span is what "across weeks" means —
    # five sessions in one busy week are a burst, not an established habit.
    # The 0.6 floor only asks the posterior to be clearly net-positive: the
    # session counts carry the evidence, and an LLM-written memory (seeded at
    # 0.4) cannot exceed 0.70 on capped behavioural support alone, so the
    # org 0.7 bar would be arithmetic, not judgement.
    personal_validated_min_sessions: int = 5
    personal_validated_min_days: int = 5
    personal_validated_min_span_days: int = 14
    personal_validated_min_confidence: float = 0.6
    # Lift the LLM-source quarantine for the session/time path. The
    # quarantine guards against a model echoing itself; corroborated-session
    # support is outcome evidence (a commit landed, tests passed) gathered
    # over weeks, which is not that. Off = LLM memories still need two
    # projects or two model families, as on the org ladder.
    personal_validated_lifts_llm_quarantine: bool = True
    # canon: everything validated needs, plus >= 6 failure-free independent
    # sessions (the smallest run for which Wald's SPRT at the canon error
    # rates, 5 %/5 %, accepts p >= 0.85 over p <= 0.5: ceil(log 19 / log 1.7)),
    # support from >= 2 distinct projects (canon is cross-project knowledge),
    # a structurally cross-project memory, >= 2 human confirmations on
    # distinct days (``memee validate`` from the CLI, or an interview
    # answer), and a 30-day span. Model-judged evidence alone never suffices.
    personal_canon_min_sessions: int = 6
    personal_canon_min_projects: int = 2
    personal_canon_min_human_confirmations: int = 2
    personal_canon_min_span_days: int = 30

    # Lifecycle
    hypothesis_ttl_days: int = 90
    # Days without a recorded use before a memory is archived (0 = never).
    # Decisions, human-written and pinned memories are exempt: see
    # ``lifecycle.is_durable``.
    archive_unused_days: int = 60
    aging_interval_hours: int = 24

    # Episodic memory retention (F2). Episodes older than this are *archived*
    # (status → 'archived'), never deleted — a timeline is folded away, not
    # collected. Override with ``MEMEE_EPISODE_TTL_DAYS``.
    episode_ttl_days: int = 180

    # Smart router / briefing
    #
    # v2.4.19 raised this 500 → 1200. Briefing bullets used to carry the
    # title alone, so 500 tokens bought 5-7 headlines; since bullets now
    # carry a ~200-char excerpt of the memory body (docs/one-memory-plan.md
    # item 1.1) the same 500 would buy two. 1200 keeps the same bullet
    # count with the content the agent needs to act without a second
    # round-trip — still ~12x cheaper than dumping the whole store into
    # CLAUDE.md. Override with ``MEMEE_BRIEF_TOKEN_BUDGET``.
    brief_token_budget: int = 1200
    # Lines on later prompts carry dates and corrections (engine/currency) too.
    brief_lines_current: bool = True
    # A second model that confirms what the first one found (engine/currency).
    # Empty, or not answering = the first one confirms its own claim.
    currency_confirm_base_url: str = ""
    currency_confirm_model: str = ""
    currency_confirm_api_key: str = ""

    # API
    api_host: str = "127.0.0.1"
    api_port: int = 7878

    # CMAM (Claude Managed Agents Memory) adapter — optional, off by default
    cmam_enabled: bool = False
    cmam_backend: str = "fs"                  # "fs" (local dir) or "api" (Anthropic)
    cmam_store_id: str = "memee-canon"
    cmam_local_root: Path | None = None       # defaults to ~/.memee/cmam/<store_id>
    cmam_api_base: str = "https://api.anthropic.com"
    cmam_redact: bool = True

    # ``.memee`` pack signing key. Optional; if set, ``memee pack export``
    # signs the pack with this ed25519 PEM private key. The CLI flag
    # ``--key`` takes precedence over the env var.
    pack_key: Path | None = None

    # LLM extraction for `memee import --llm` (docs/import-history.md phase 3).
    # Any OpenAI-compatible endpoint — the default points at a local server on
    # :8000 (oMLX / vLLM / LM Studio style: no tokens spent, no history leaves
    # the machine). Set these to YOUR setup — the model name must match what
    # your server serves, and the base URL your port (Ollama users:
    # http://localhost:11434/v1). Override with ``MEMEE_LLM_BASE_URL`` /
    # ``MEMEE_LLM_API_KEY`` / ``MEMEE_LLM_MODEL``. The key is optional (many
    # local servers ignore it). ``--llm`` is opt-in; without it import never
    # calls out, so these defaults are inert for the common no-LLM path.
    llm_base_url: str = "http://127.0.0.1:8000/v1"
    llm_api_key: str = ""
    llm_model: str = "local-model"
    llm_timeout: int = 180

    # Session write-back LLM extraction (`memee learn --drain`, docs above
    # "Session write-back"). Empty means "use the importer's endpoint and
    # model above" (``MEMEE_LLM_BASE_URL`` / ``MEMEE_LLM_MODEL``), so one
    # local server serves both. The drain worker runs unattended, so it can
    # also carry its own always-on endpoint plus a fallback for when that
    # box is busy. ``MEMEE_SESSION_LLM_*``.
    session_llm_base_url: str = ""
    session_llm_fallback_base_url: str = ""
    session_llm_model: str = ""
    session_llm_api_key: str = ""
    # The fallback is a different server: its own model and key. Empty model
    # means the importer's ``llm_model`` when the fallback IS ``llm_base_url``,
    # else the primary's model. Empty key resolves per URL (``llm_api_key``,
    # then the oMLX settings file only for a loopback URL). The primary's key
    # is never sent to the fallback.
    session_llm_fallback_model: str = ""
    session_llm_fallback_api_key: str = ""
    session_llm_timeout: float = 45.0
    # Let a reasoning model think before it extracts notes. Off: on 24 sessions
    # it took 12x longer, lost 4 to timeouts and found fewer useful notes.
    session_llm_think: bool = False
    # Notes copied from fix commits ("Fix in <file>: ..."). Off: git already has
    # them, and none of 140 was ever used.
    mint_fix_commits: bool = False
    # The model that picks a task briefing's notes (engine/brief_pick). Empty =
    # no model, the rule picks. Each server has its own time limit.
    brief_pick_base_url: str = ""
    brief_pick_model: str = ""
    brief_pick_api_key: str = ""
    brief_pick_timeout: float = 12.0
    brief_pick_fallback_base_url: str = ""
    brief_pick_fallback_model: str = ""
    brief_pick_fallback_api_key: str = ""
    brief_pick_fallback_timeout: float = 5.0
    # Liveness probe (``GET /models``) budget per endpoint, seconds.
    session_llm_probe_timeout: float = 5.0
    # A typical local endpoint tops out around 4 concurrent requests
    # before it starts queueing/dropping; `memee learn --drain --concurrency`
    # defaults here, never above it unless explicitly overridden.
    session_llm_max_concurrent: int = 4
    # A retryable failure (endpoint down, timeout, connection reset — all
    # normal for a local box whose GPU queue just claimed it) backs off
    # exponentially, capped, up to this many attempts before the row is
    # marked "failed" and stops being retried automatically.
    session_llm_max_attempts: int = 5
    session_llm_backoff_base_seconds: float = 120.0
    session_llm_backoff_cap_seconds: float = 3600.0
    # Which finished sessions are NOT queued for LLM extraction at all
    # (``session_llm.excluded_session_dir``): sessions whose cwd is a temp /
    # scratch dir (``MEMEE_LEARN_SKIP_SCRATCH``, on by default), and cwds
    # matching ``MEMEE_LEARN_EXCLUDE_PATHS`` — comma-separated globs, ``~``
    # expanded, empty by default.
    learn_skip_scratch: bool = True
    learn_exclude_paths: str = ""

    # Historical import: an entity must recur in at least this many
    # conversations (title + opening turns) before frequency detection treats
    # it as a project/client — the guard that turns 3,000 personal chats into
    # a handful of real projects. ``MEMEE_IMPORT_MIN_PROJECT`` /
    # ``memee import --min-project N``.
    import_min_project: int = 3

    # Historical import — Tier 1 importance (embedding clustering). A no-LLM
    # path to "the important stuff": conversations are embedded with Memee's
    # own local model and greedily grouped by cosine similarity. A big,
    # recurring cluster is a real topic/project; a singleton is one-off noise.
    # ``import_cluster_sim`` is the cosine threshold to join a cluster;
    # ``import_min_cluster`` is how many members make a cluster "important".
    # ``MEMEE_IMPORT_CLUSTER_SIM`` / ``MEMEE_IMPORT_MIN_CLUSTER`` /
    # ``memee import --cluster``.
    import_cluster_sim: float = 0.55
    import_min_cluster: int = 3

    # Historical import — smart consolidated import. When clustering is on, each
    # important cluster folds into ONE memory (not one episode per
    # conversation); one-off noise is dropped by default. ``--keep-noise``
    # stores the noise instead as a low-confidence memory with a short
    # half-life, so the lifecycle decay ages it out fast unless it proves
    # useful. ``MEMEE_IMPORT_NOISE_HALF_LIFE`` (days).
    import_noise_half_life: float = 3.0

    # Historical import — group-by-project consolidation. For a source without
    # explicit projects (ChatGPT), raw embedding clusters are often junk
    # ("Here", "NO", a stray name) while frequency-detected projects (Contoso,
    # NTL, Hartmann) are clean. So ``--group-by auto`` consolidates per DETECTED
    # PROJECT instead of per embedding cluster whenever the detected projects
    # cover at least this fraction of the relevant conversations; below it, it
    # falls back to embedding clustering. ``MEMEE_IMPORT_PROJECT_GROUP_MIN_COVERAGE``.
    import_project_group_min_coverage: float = 0.30
    # In group-by-project import, keep only work-anchored (professional) project
    # buckets; personal frequency-detected topics (countries, games, news) are
    # dropped as noise rather than minted as fake projects.
    # ``MEMEE_IMPORT_PROJECTS_PROFESSIONAL_ONLY``.
    import_projects_professional_only: bool = True

    # Historical import — known-project whitelist. Frequency detection on 3,000
    # raw ChatGPT conversations cannot tell a real client (Contoso) from a
    # recurring *news* topic (Rusko) or a game (BF6): both recur, both carry
    # market/media vocabulary. But a prior Claude import has already seeded the
    # brain with the operator's REAL project list. When enabled, group-by-project
    # import restricts consolidation to buckets whose entity matches one of those
    # already-known projects (case-insensitive, word-boundary, substring for
    # multi-word names — "Contoso" ⊂ "Contoso Brand"); every other detected entity
    # is discarded as noise and never minted as a Project. This is what lets a
    # ChatGPT import *continue* the projects a Claude import established rather
    # than inventing ~100 spurious ones.
    #
    # ``import_match_known_projects`` is the master switch for *auto*-enabling the
    # whitelist: when on (default) and the brain already holds at least
    # ``import_match_known_min_projects`` projects, group-by-project/auto import
    # turns the whitelist on by itself. A clean brain (no prior import) has no
    # whitelist to apply, so it stays off and the import behaves exactly as it
    # does today (professional-only frequency detection). ``--match-known`` /
    # ``--no-match-known`` / ``--known-only`` override the auto decision.
    # ``MEMEE_IMPORT_MATCH_KNOWN_PROJECTS`` / ``MEMEE_IMPORT_MATCH_KNOWN_MIN_PROJECTS``.
    import_match_known_projects: bool = True
    import_match_known_min_projects: int = 3

    # Historical import — domain-agnostic importance. The frequency detector and
    # the ``_WORK_VOCAB`` list lean on one person's registers (marketing +
    # engineering); a lawyer's or a doctor's work conversations share none of
    # those words, so relying on work-vocab to decide what matters over-fits one
    # operator. Instead importance is carried by RECURRENCE (cluster size — a
    # theme worth remembering comes back) which is true in every field, and,
    # when ``--llm`` is on, by an LLM judge that reads the cluster and decides
    # coherence + a human name (``import_llm_judge``). Work-vocab is demoted to
    # a *hint* (it nudges realm toward professional) and is no longer a keep/drop
    # gate for clustered/LLM imports.
    #
    # ``import_importance`` selects the primary mechanism:
    #   "auto"  — size-based clusters, refined by the LLM judge when --llm (default)
    #   "size"  — size-based clusters only (never call the judge)
    #   "llm"   — same as auto but insists on the judge (skip a cluster the judge
    #             can't be reached for is NOT done — it still falls back to size)
    # ``import_llm_judge`` is the master switch for calling ``judge_cluster``
    # when ``--llm`` is set. ``MEMEE_IMPORT_IMPORTANCE`` / ``MEMEE_IMPORT_LLM_JUDGE``.
    import_importance: str = "auto"
    import_llm_judge: bool = True

    # Whether a bulk import may write to the personal Timeline. Off by default:
    # the Timeline is a curated log of what actually happened, not a 1:1 mirror
    # of every imported conversation. With this off, import still creates
    # memories/profile facts; it just never firehoses episodes (an early run
    # dumped ~3k of them). Turn on for a granular, episode-per-conversation
    # import. ``MEMEE_IMPORT_CREATE_EPISODES``.
    import_create_episodes: bool = False

    model_config = {"env_prefix": "MEMEE_"}


def get_settings() -> Settings:
    """Get fresh settings (re-reads env vars)."""
    return Settings()


settings = Settings()

