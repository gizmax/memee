"""Import historical memory from other agents into Memee.

The transcript miner (``engine/transcript.py``) closes the loop for a
*live* Claude Code session: it reads the JSONL the harness just wrote and
mines the corrections out of it. But every operator arrives with years of
history already sitting in ChatGPT, Claude, Cursor and a pile of notes —
and none of it is in Memee yet.

This module is the batch on-ramp for that backlog. It reuses the same
heuristics as the live miner (``transcript.extract_candidates``) plus two
extractors the live path never needed — episodes (what you worked on) and
profile facts (who you are) — and pours the result through the same write
discipline every other Memee surface uses: hard blocklist, PII redaction,
realm/sensitivity classification, and the quality gate for dedup.

Design, from ``docs/import-history.md``:

* **Nothing lands blind.** Default is a **dry-run** that only counts.
  ``--commit`` writes into the **staging pen** (invisible to agents) unless
  ``--active`` is passed. So the untrusted historical text is quarantined
  exactly like any other write until a human reviews it.
* **Three kinds of output.** Lessons / anti-patterns (professional →
  ``Memory``), episodes (project/personal → ``Episode``), and profile facts
  (personal → ``ProfileFact``).
* **Provenance for rollback.** Every memory is stamped
  ``source_agent=import:<source>`` / ``source_session=<conversation id>`` so
  a bad import can be undone wholesale with ``memee forget --source
  import:<source>``.
* **Idempotent.** A second run merges memories through the quality gate,
  skips episodes whose conversation was already imported, and upserts
  profile facts in place — so re-running is safe.

Adapters (``engine/import_adapters/``) turn each source's export into a
common ``list[Conversation]``; this module owns everything downstream.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

# A single conversation can be enormous (a year-long ChatGPT thread). Cap the
# total prose we hand the heuristics per conversation, mirroring the transcript
# miner's byte cap — the corrections worth mining are dense, not spread across
# a megabyte of pasted logs.
MAX_TURNS_PER_CONVERSATION = 400
MAX_TURN_CHARS = 8000
# Episode summary excerpt sizes.
_MAX_EP_TITLE = 200
_MAX_EP_SUMMARY = 800
# A conversation is only worth an episode if it reads like "work on
# something" — a real title or enough substance, not a one-line throwaway.
_MIN_WORK_USER_CHARS = 40


# ── Common model (adapters produce this) ─────────────────────────────────


@dataclass
class Turn:
    """One conversational turn, flattened to prose."""

    role: str  # "user" | "assistant" (others dropped by adapters)
    text: str
    ts: datetime | None = None


@dataclass
class Conversation:
    """One imported conversation, source-agnostic."""

    id: str
    title: str = ""
    started_at: datetime | None = None
    turns: list[Turn] = field(default_factory=list)


# ── Import summary ────────────────────────────────────────────────────────


@dataclass
class ImportSummary:
    """What an import run did (or would do, in dry-run)."""

    source: str = ""
    conversations: int = 0
    lessons: int = 0
    episodes: int = 0
    profile_facts: int = 0
    decisions: int = 0
    facts: int = 0
    skipped_noise: int = 0
    deduped: int = 0
    hard_blocked: int = 0
    committed: bool = False
    active: bool = False
    llm: bool = False
    # Project detection (phase 1) — name → number of conversations it appears in.
    projects: dict[str, int] = field(default_factory=dict)
    projects_created: int = 0
    # Known-project whitelist (phase 1.5). Whether the import restricted itself
    # to projects already present in the brain, and how many such projects it
    # matched against.
    match_known: bool = False
    known_projects: int = 0
    # Relevance filter (phase 2).
    relevant: int = 0
    noise_conversations: int = 0
    # Tier 1 importance — embedding clustering (optional, `--cluster`).
    clustered: bool = False
    cluster_topics: dict[str, int] = field(default_factory=dict)  # label → size
    cluster_noise: int = 0
    cluster_rescued: int = 0   # noise convs pulled into an important topic
    cluster_demoted: int = 0   # one-off convs dropped despite a work word
    # Smart consolidated import — one memory per important cluster/project.
    consolidated: bool = False
    # How members were grouped: "project" (per detected project) or "cluster"
    # (per embedding cluster). Chosen by --group-by (auto picks one).
    group_mode: str = ""
    consolidated_memories: int = 0   # important clusters written as 1 memory each
    consolidated_from: int = 0       # conversations folded into those memories
    consolidated_projects: list[str] = field(default_factory=list)  # cluster labels
    noise_dropped: int = 0           # one-off conversations discarded as noise
    noise_kept: int = 0              # one-off memories kept low-conf (--keep-noise)
    reduction_ran: bool = False      # post-import dream/lifecycle pass ran
    reduction_stats: dict = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "source": self.source,
            "conversations": self.conversations,
            "lessons": self.lessons,
            "episodes": self.episodes,
            "profile_facts": self.profile_facts,
            "decisions": self.decisions,
            "facts": self.facts,
            "skipped_noise": self.skipped_noise,
            "deduped": self.deduped,
            "hard_blocked": self.hard_blocked,
            "committed": self.committed,
            "active": self.active,
            "llm": self.llm,
            "projects": dict(self.projects),
            "projects_created": self.projects_created,
            "match_known": self.match_known,
            "known_projects": self.known_projects,
            "relevant": self.relevant,
            "noise_conversations": self.noise_conversations,
            "clustered": self.clustered,
            "cluster_topics": dict(self.cluster_topics),
            "cluster_noise": self.cluster_noise,
            "cluster_rescued": self.cluster_rescued,
            "cluster_demoted": self.cluster_demoted,
            "consolidated": self.consolidated,
            "group_mode": self.group_mode,
            "consolidated_memories": self.consolidated_memories,
            "consolidated_from": self.consolidated_from,
            "consolidated_projects": list(self.consolidated_projects),
            "noise_dropped": self.noise_dropped,
            "noise_kept": self.noise_kept,
            "reduction_ran": self.reduction_ran,
            "reduction_stats": dict(self.reduction_stats),
            "notes": list(self.notes),
        }

    def projects_line(self) -> str:
        """``detected 3 projects: Contoso(50), NTL(12), Fold(8)``."""
        if not self.projects:
            return "detected 0 projects"
        top = sorted(self.projects.items(), key=lambda kv: (-kv[1], kv[0]))
        shown = ", ".join(
            (f"{name}({n})" if n else name) for name, n in top[:8]
        )
        more = "…" if len(top) > 8 else ""
        return f"detected {len(self.projects)} projects: {shown}{more}"

    def clusters_line(self) -> str:
        """``2 important topics (embedding clusters): Contoso(52), NTL(43) ·
        118 one-off conversations (noise)`` — the Tier 1 importance summary."""
        if not self.clustered:
            return ""
        top = sorted(self.cluster_topics.items(), key=lambda kv: (-kv[1], kv[0]))
        shown = ", ".join(f"{label}({n})" for label, n in top[:8])
        more = "…" if len(top) > 8 else ""
        head = shown + more if shown else "none"
        return (
            f"{len(self.cluster_topics)} important topics (embedding clusters): "
            f"{head} · {self.cluster_noise} one-off conversations (noise)"
        )

    def consolidation_line(self) -> str:
        """The reduction one-liner: ``would consolidate into N project/topic
        memories (Contoso, Claude Code, NTL…) from M conversations · K one-off
        dropped as noise · would import P profile facts, Q projects``. Makes
        the M-conversations → N-memories reduction the headline."""
        if not self.consolidated:
            return ""
        verb = "consolidated" if self.committed else "would consolidate"
        # Per-project vs per-cluster grouping: name it so the operator sees
        # which one auto chose.
        unit = "project" if self.group_mode == "project" else "project/topic"
        labels = ", ".join(self.consolidated_projects[:8])
        more = "…" if len(self.consolidated_projects) > 8 else ""
        head = f" ({labels}{more})" if labels else ""
        noise = f"{self.noise_dropped} one-off dropped as noise"
        if self.noise_kept:
            noise += f", {self.noise_kept} kept low-confidence"
        pv = "imported" if self.committed else "would import"
        return (
            f"{verb} into {self.consolidated_memories} {unit} "
            f"memories{head} from {self.consolidated_from} conversations · "
            f"{noise} · {pv} {self.profile_facts} profile facts, "
            f"{self.projects_created} projects"
        )

    def summary_line(self) -> str:
        """The human-readable one-liner the CLI prints."""
        if self.consolidated:
            return self.consolidation_line()
        verb = "imported" if self.committed else "would import"
        dedup = f", {self.deduped} deduped" if self.deduped else ""
        blocked = f", {self.hard_blocked} hard-blocked" if self.hard_blocked else ""
        head = (
            f"{self.projects_line()} · "
            f"{self.relevant} relevant conversations, "
            f"{self.noise_conversations} skipped as noise{dedup}{blocked} · "
            f"{verb} {self.decisions} decisions, {self.lessons} lessons, "
            f"{self.facts} facts, {self.episodes} episodes, "
            f"{self.profile_facts} profile facts."
        )
        if self.committed:
            where = "active knowledge base" if self.active else "staging pen"
            return f"{head} Written to the {where}."
        return f"{head} Run with --commit to stage them."


# ── Profile-fact heuristics ──────────────────────────────────────────────
#
# Deliberately narrow, bilingual (cs/en), and anchored to first-person
# self-description. A profile fact is a claim the *user* makes about
# themselves ("my name is…", "I live in…", "I prefer…"), not something an
# assistant said about them.

_PROFILE_PATTERNS: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    (
        "name",
        re.compile(
            r"(?:my name is|i am called|i'?m called|call me|"
            r"jmenuji? se|jmenuju se|říkej mi|rikej mi)\s+"
            r"([\w'\-áčďéěíňóřšťúůýž]+(?:\s+[\w'\-áčďéěíňóřšťúůýž]+)?)",
            re.IGNORECASE,
        ),
    ),
    (
        "location",
        re.compile(
            r"(?:i live in|i'?m based in|i am based in|"
            r"bydlím v|bydlim v|žiju v|ziju v|jsem z)\s+"
            r"([\w'\-áčďéěíňóřšťúůýž]+(?:[ ,][\w'\-áčďéěíňóřšťúůýž]+){0,3})",
            re.IGNORECASE,
        ),
    ),
    (
        "timezone",
        re.compile(
            r"(?:my timezone is|i'?m in (?:the )?timezone|"
            r"moje časové pásmo je|jsem v pásmu)\s+"
            r"([\w'\-+/:]+)",
            re.IGNORECASE,
        ),
    ),
    (
        "preferences",
        re.compile(
            r"(?:i prefer|i really like to|preferuji|preferuju|mám rád[aei]?|mam rad[aei]?)\s+"
            r"(.{4,80})",
            re.IGNORECASE,
        ),
    ),
)


def _extract_profile_facts(turns: list[Turn]) -> dict[str, str]:
    """Personal facts the user stated about themselves, keyed by topic.

    Only the first match per topic is kept (an early "my name is" beats a
    later one), so the returned mapping is stable and small.
    """
    facts: dict[str, str] = {}
    for turn in turns:
        if turn.role != "user":
            continue
        text = (turn.text or "").strip()
        if not text:
            continue
        for topic, pat in _PROFILE_PATTERNS:
            if topic in facts:
                continue
            m = pat.search(text)
            if not m:
                continue
            value = m.group(1).strip().strip(".,:;!? ")
            if topic in ("name", "location"):
                value = _trim_connectives(value)
                # A real name/place is a proper noun: its first token is
                # capitalised. This rejects false friends like "jsem z něj
                # nadšený" ("I'm excited about it") masquerading as a location.
                first = value.split()[0] if value.split() else ""
                if not first[:1].isupper():
                    continue
            if topic == "preferences":
                # "mám rád …" only yields a preference when what follows names
                # a thing, not a clause ("mám rád, když …"). Drop clause openers.
                words = value.lower().split()
                if not words or words[0] in _PREF_CLAUSE_STOP:
                    continue
            if len(value) >= 2:
                facts[topic] = value
    return facts


# Clause openers that turn "mám rád …" into a sentence, not a stated preference.
_PREF_CLAUSE_STOP = {
    "když", "kdyz", "že", "ze", "to", "jak", "aby", "abych", "abys",
    "and", "a", "when", "that", "how", "the", "být", "byt",
}


# Words that mark where a captured name/location has run past its subject —
# "my name is Tom and I live in…" should keep "Tom", not "Tom and I live".
_CONNECTIVES = {
    "and", "a", "but", "i", "who", "which", "that", "ale", "protože",
    "who's", "im", "and i", "or", "the",
}


def _trim_connectives(value: str) -> str:
    """Cut a captured name/location at the first connective word."""
    words = value.split()
    kept: list[str] = []
    for w in words:
        if w.lower() in _CONNECTIVES:
            break
        kept.append(w)
    return " ".join(kept) if kept else value


# ── Episode extraction ────────────────────────────────────────────────────


def _looks_like_work(conv: Conversation) -> tuple[bool, str, str]:
    """Decide whether ``conv`` is worth an episode; derive (title, summary).

    Returns ``(is_work, title, summary)``. A conversation earns an episode
    when it has a real title, or a substantial first user turn — a one-line
    "what's 2+2" throwaway does not. A source that ships a pre-written summary
    (Claude export) carries it as an assistant turn with no user turn, so the
    assistant text stands in for the "substance" check there.
    """
    users = [t for t in conv.turns if t.role == "user" and (t.text or "").strip()]
    assistants = [
        t for t in conv.turns if t.role == "assistant" and (t.text or "").strip()
    ]
    first_user = (users[0].text.strip() if users else "").strip()

    title = (conv.title or "").strip()
    if not title:
        title = first_user or (assistants[0].text.strip() if assistants else "")
    title = re.sub(r"\s+", " ", title).strip()
    if len(title) > _MAX_EP_TITLE:
        title = title[: _MAX_EP_TITLE - 1].rsplit(" ", 1)[0] + "…"

    total_user_chars = sum(len((t.text or "").strip()) for t in users)
    total_assistant_chars = sum(len((t.text or "").strip()) for t in assistants)
    has_substance = bool(users) or total_assistant_chars >= _MIN_WORK_USER_CHARS
    is_work = (
        len(title) >= 10
        and (
            len((conv.title or "").strip()) >= 10
            or total_user_chars >= _MIN_WORK_USER_CHARS
            or total_assistant_chars >= _MIN_WORK_USER_CHARS
        )
        and has_substance
    )

    # Summary: what was asked, and how it ended (or the pre-written summary).
    parts: list[str] = []
    if first_user:
        parts.append(first_user[:_MAX_EP_SUMMARY])
    if assistants:
        last_a = assistants[-1].text.strip()
        if last_a:
            prefix = "→ " if first_user else ""
            parts.append(prefix + last_a[:_MAX_EP_SUMMARY])
    summary = "\n\n".join(parts)
    return is_work, title, summary


# ── Phase 1: project / entity detection ───────────────────────────────────
#
# A real ChatGPT export is 3,000 conversations, most of them personal noise
# (recipes, jokes, politics). His projects hide in the minority, and they give
# themselves away by *recurring*: "Contoso" in 50 titles, "NTL" in 12. So the
# detector counts capitalised entities across every title + opening turn and
# keeps the ones that recur past a threshold — minus a stoplist of generic and
# personal words that would otherwise masquerade as projects.

# Generic / personal words that look like entities but never name a project.
# Bilingual (cs/en); lowercased for comparison.
_PROJECT_STOPLIST = {
    # Czech function words that survive title-casing.
    "a", "i", "o", "u", "v", "z", "k", "s", "na", "do", "od", "za", "po",
    "pro", "při", "pri", "nebo", "ale", "jako", "mezi", "the", "and", "or",
    "for", "with", "how", "what", "why", "when", "jak", "co", "proč", "proc",
    "kdy", "kde", "je", "to", "se", "si", "že", "ze", "by", "má", "ma",
    # Generic work / chat vocabulary — real but not a project name.
    "chat", "recept", "recipe", "analýza", "analyza", "analysis", "překlad",
    "preklad", "translation", "strategie", "strategy", "email", "e-mail",
    "text", "kód", "kod", "code", "projekt", "project", "plán", "plan",
    "nápad", "napad", "idea", "otázka", "otazka", "question", "help", "pomoc",
    "shrnutí", "shrnuti", "summary", "prompt", "návrh", "navrh", "draft",
    "python", "javascript", "react", "docker", "api", "sql", "app", "web",
    "claude", "chatgpt", "gpt", "openai", "anthropic", "google", "apple",
    # Consumer tech / big platforms that recur a lot but name no project.
    "iphone", "ipad", "mac", "macbook",
    "android", "samsung", "windows", "linux", "youtube", "netflix",
    "facebook", "instagram", "spotify", "amazon", "microsoft", "twitter",
    # Days / months / generic time.
    "leden", "únor", "unor", "březen", "brezen", "duben", "květen", "kveten",
    "monday", "tuesday", "january", "february",
    # Generic acronyms / geopolitics that recur but name no project.
    "eu", "ai", "usa", "čr", "cr", "us", "uk", "cz", "sk", "pr", "hr", "it",
    "ceo", "cto", "b2b", "b2c", "gpt", "llm", "mcp", "new", "we",
    # NB: the *operator's own name* is not hardcoded here — it's derived from
    # the profile at detection time (``_user_name_stopwords``) so this works
    # for any user, not one person. Likewise no hardcoded public figures:
    # frequency + clustering handle transient noise domain-agnostically.
    # Generic English words that survive title-casing and masquerade as
    # entities on raw ChatGPT data ("Here is…", "NO", "Each…", "English",
    # "TRANSPARENT"). Two-char generics slip past the len<2 guard, so list them.
    "here", "there", "no", "yes", "ok", "okay", "yeah", "sure", "each", "every",
    "english", "eng", "transparent", "please", "thanks", "thank", "hi", "hello",
    "hey", "then", "this", "that", "these", "those", "also", "just", "now",
    "phone", "os", "brand", "gervaise", "celsia", "best", "right", "go",
    "early", "create", "mini",
    # More Czech imperatives / pronouns that open a clause and title-case.
    "podívej", "podivej", "srovnej", "přelož", "prelož", "prelozit", "porovnej",
    "vás", "vas", "vám", "vam", "nás", "nas", "nám", "nam", "vy", "my", "on",
    "ona", "ono", "oni", "mě", "me", "tě", "te",
    # Czech imperatives / pronouns / question words that open sentences and so
    # slip past the mid-sentence filter when they appear mid-line too.
    "napiš", "napis", "dej", "vymysli", "udělej", "udelej", "najdi", "vytvoř",
    "vytvor", "reaguj", "shrň", "shrn", "vylepši", "vylepší", "chci", "mám",
    "mam", "jsi", "jsem", "jaké", "jake", "jaký", "jaky", "kdo", "kolik",
    "kdy", "kde", "když", "kdyz", "pokud", "tak", "jinak", "ano", "ne", "ahoj",
    "já", "ja", "více", "vice", "nejlepší", "nejlepsi", "create", "clean",
    "make", "write", "give", "find", "reagovat", "prosím", "prosim",
}

# Work-vocabulary the relevance filter accepts even without a detected entity.
# Deliberately CROSS-DOMAIN — Memee is not a marketing tool. A conversation that
# talks work in ANY profession's register survives; a recipe or a joke does not.
# (The fully domain-agnostic path is embedding clusters + the LLM judge; this
# keyword set is the offline/no-LLM fallback, so breadth matters most here.)
# Primarily English with common Czech twins; other languages lean on clustering.
_WORK_VOCAB = {
    # ── Cross-domain business / office (any white-collar work) ──
    "project", "projekt", "client", "klient", "customer", "meeting", "schůzka",
    "deadline", "budget", "rozpočet", "invoice", "faktura", "contract",
    "smlouva", "proposal", "nabídka", "report", "zpráva", "presentation",
    "prezentace", "deck", "strategy", "strateg",
    "vendor", "supplier", "dodavatel", "stakeholder", "workflow", "process",
    "proces", "policy", "compliance", "audit", "quarter", "kvartál",
    # ── Law ──
    "legal", "právní", "law", "case", "případ", "matter", "litigation", "spor",
    "court", "soud", "contract", "clause", "statute", "zákon", "plaintiff",
    "defendant", "deposition", "filing", "hearing", "jednání", "settlement",
    "appeal", "odvolání", "counsel", "advokát", "patent", "trademark",
    "lease", "liability", "damages", "žaloba", "dispute", "arbitration",
    # ── Medicine / health ──
    "patient", "pacient", "diagnosis", "diagnóza", "treatment", "léčba",
    "symptom", "prescription", "referral", "clinical", "klinick",
    "dose", "dávka", "therapy", "terapie", "surgery", "operace", "follow-up",
    "chart", "protocol", "protokol", "trial", "medication", "lék",
    "vyšetření", "screening",
    # ── Finance / accounting ──
    "tax", "daň", "vat", "dph", "ledger", "účet", "účetnictví", "accounting",
    "budget", "forecast", "revenue", "výnos", "expense", "náklad",
    "depreciation", "odpis", "payroll", "mzda", "reconciliation", "balance",
    "rozvaha", "portfolio", "valuation", "ocenění", "deduction", "return",
    "cashflow", "cash flow", "invoice", "účtenka", "audit",
    # ── Real estate / property ──
    "property", "nemovitost", "listing", "tenant", "nájemník", "mortgage",
    "hypotéka", "closing", "appraisal", "escrow", "lease", "pronájem",
    # ── Education / academia / science ──
    "course", "kurz", "curriculum", "lecture", "přednáška", "syllabus",
    "thesis", "diplomka", "paper", "research", "výzkum", "grant", "student",
    "grade", "známka", "semester", "citation", "citace", "methodology",
    "hypothesis", "hypotéza", "dataset", "experiment", "sample", "vzorek",
    "analysis", "analýza", "peer review", "publication", "publikace",
    # ── HR / operations / sales ──
    "hiring", "nábor", "candidate", "kandidát", "onboarding", "recruitment",
    "procurement", "logistics", "logistika", "inventory", "sklad", "staffing",
    "performance", "lead", "pipeline", "deal", "obchod", "quota", "prospect",
    "negotiation", "jednání", "account", "quote", "poptávka",
    # ── Writing / journalism / creative ──
    "article", "článek", "draft", "koncept", "edit", "publish", "interview",
    "rozhovor", "source", "story", "manuscript", "chapter", "kapitola",
    "manuscript", "editorial", "deadline",
    # ── Marketing / brand / advertising ──
    "kampaň", "kampan", "campaign", "brief", "brand", "branding", "agentura",
    "agency", "positioning", "pozicování", "launch", "reklam", "reklama",
    "advert", "marketing", "pitch", "copy", "copywriting", "salience",
    "audience", "cílovka", "cilovka", "segment", "insight", "messaging",
    "tagline", "slogan", "media", "atl", "ntl", "pr", "influencer",
    "kreativa", "creative", "spot", "billboard", "ooh",
    # ── Product / growth ──
    "product", "produkt", "feature", "roadmap", "pricing", "cena", "growth",
    "retention", "funnel", "konverze", "conversion", "market", "trh",
    "competitor", "konkuren", "gtm", "b2b", "revenue", "churn",
    # ── Engineering / technical / trades ──
    "code", "kód", "kod", "bug", "deploy", "server", "database", "databáze",
    "databaze", "schema", "schéma", "api", "endpoint", "function", "funkce",
    "refactor", "test", "retry", "timeout", "parser", "exception",
    "migrace", "migration", "repo", "git", "billing", "subscription",
    "runbook", "log", "contractor", "site", "permit", "blueprint",
    "materials", "install", "inspection", "estimate", "rozpočet",
}


# A capital is only meaningful as an entity when it appears *mid-sentence*.
# Czech (and English) capitalise the first word of every sentence, so a
# sentence-initial "Napiš" / "Dej" / "Jsi" / "What" is a verb or pronoun, not
# a brand — this single rule kills the overwhelming majority of false
# projects. Real clients (Contoso, NTL, Hartmann) recur in the body of
# sentences, so they survive it.
_SENTENCE_ENDERS = set(".!?:;•·\n\r\t\"'()[]{}-–—…*#>|/")

# Uppercase letters across the scripts Memee must serve. NB: a naive ``[A-ZÁ-Ž]``
# range is WRONG for Latin — the Unicode span Á(U+00C1)…Ž(U+017D) sweeps up
# lowercase accented letters (á, č, ě, …), so those are enumerated. Cyrillic
# (U+0400–042F) and Greek (U+0391–03A9) uppercase ARE clean ranges — their
# lowercase letters live in a later block — so a Russian/Ukrainian/Greek user's
# project names (Кремль, Проект-Альфа, Ελλάδα) get frequency-detected too, not
# only Latin-script ones. Scripts without letter case (CJK, Arabic, Hebrew) have
# no Title-Case signal and rely on the embedding-cluster path instead.
_UPPER = (
    "A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ"          # Latin + Czech
    "ÄÖÜẞÑØÅÆŒŁÇĞİŞÐÞŐŰÀÂÆÈÊËÎÏÔÙÛŸÁÉÍÓÚÝ"  # de/es/fr/nordic/pl/tr/pt uppercase
    "Ѐ-Я"                          # Cyrillic
    "Α-Ω"                          # Greek
)
_UPPER_RE = re.compile(f"[{_UPPER}]")


def _is_sentence_initial(text: str, start: int) -> bool:
    j = start - 1
    while j >= 0 and text[j] in " ":
        j -= 1
    if j < 0:
        return True
    return text[j] in _SENTENCE_ENDERS


def _title_case_entities(text: str) -> set[str]:
    """Candidate entity strings from ``text``: mid-sentence Title-cased words /
    short phrases, plus all-caps acronyms (NTL, ATL).

    Each phrase contributes both the full form *and* its individual
    capitalised tokens, so "Contoso PR" and "Contoso Brand" both still count the
    recurring "Contoso" — otherwise a client that shows up in varied phrasings
    would split its own vote below the threshold. Sentence-initial capitals are
    dropped (see :func:`_is_sentence_initial`).
    """
    if not text:
        return set()
    out: set[str] = set()
    for m in re.finditer(
        rf"([{_UPPER}][\w&]+(?:\s+[{_UPPER}0-9][\w&]+){{0,2}})", text
    ):
        phrase = m.group(1).strip()
        toks = phrase.split()
        if _is_sentence_initial(text, m.start()):
            # The phrase opens the sentence, so its FIRST token is a
            # capitalised article/verb ("The Mercer audit", "Draft the …") —
            # but a later capitalised token can still be a real entity. Keep
            # those, drop the leading one. This is what lets "The Vertex ledger"
            # detect "Vertex" the same as a lowercase-led "the Henderson matter".
            for tok in toks[1:]:
                if _UPPER_RE.match(tok) and len(tok) >= 2:
                    out.add(tok)
            continue
        out.add(phrase)
        if len(toks) > 1:
            for tok in toks:
                if _UPPER_RE.match(tok) and len(tok) >= 2:
                    out.add(tok)
    # Standalone acronyms of 2-5 uppercase letters, also mid-sentence only.
    for m in re.finditer(rf"\b([{_UPPER}]{{2,5}})\b", text):
        if _is_sentence_initial(text, m.start()):
            continue
        out.add(m.group(1).strip())
    return out


def _entity_key(entity: str) -> str:
    return re.sub(r"\s+", " ", entity).strip().lower()


def _entity_probe_text(conv: Conversation) -> str:
    """Title + the opening user turns — where a project name announces itself."""
    parts = [conv.title or ""]
    users = [t for t in conv.turns if t.role == "user" and (t.text or "").strip()]
    for t in users[:2]:
        parts.append((t.text or "")[:500])
    return "\n".join(parts)


def _user_name_stopwords(session: "Session | None" = None) -> set[str]:
    """The current user's own name, tokenised, to stoplist during detection.

    A person's own name recurs across their conversations but is never a
    project — true for every user, so it is derived, not hardcoded. Source
    order: ``MEMEE_USER_NAME`` env, else the ``name`` profile fact. Returns
    lowercase whole-name and individual-token keys (e.g. "Ada Lovelace" →
    {"ada lovelace", "ada", "lovelace"}). Empty when no name is known.
    """
    import os as _os

    name = (_os.environ.get("MEMEE_USER_NAME") or "").strip()
    if not name:
        try:
            from memee.storage.models import ProfileFact

            sess = session or _open_session()
            row = (
                sess.query(ProfileFact)
                .filter(ProfileFact.topic == "name")
                .first()
            )
            if row and row.content:
                name = row.content.strip()
            if session is None:
                sess.close()
        except Exception:  # pragma: no cover — detection must not depend on it
            name = ""
    if not name:
        return set()
    stop = {_entity_key(name)}
    for tok in name.split():
        k = _entity_key(tok)
        if len(k) >= 2:
            stop.add(k)
    return {s for s in stop if s}


def detect_projects(
    conversations: list[Conversation], *, min_project: int | None = None,
    extra_stop: "set[str] | None" = None,
) -> dict[str, int]:
    """Frequency-detect recurring project/client entities.

    Returns ``{canonical_name: conversation_count}`` for every entity that
    recurs in at least ``min_project`` conversations and is not stoplisted.
    ``extra_stop`` adds per-run stopwords (e.g. the user's own name) on top of
    the static generic list.
    """
    if min_project is None:
        from memee.config import settings

        min_project = settings.import_min_project
    min_project = max(1, int(min_project))
    stop = _PROJECT_STOPLIST if not extra_stop else (_PROJECT_STOPLIST | extra_stop)

    # For each canonical key, how many conversations it appears in, and the
    # most common surface form to display.
    conv_counts: dict[str, int] = {}
    forms: dict[str, dict[str, int]] = {}

    for conv in conversations:
        probe = _entity_probe_text(conv)
        seen_here: set[str] = set()
        for ent in _title_case_entities(probe):
            key = _entity_key(ent)
            if len(key) < 2 or key in stop:
                continue
            if key.isdigit():
                continue
            if key in seen_here:
                continue
            seen_here.add(key)
            conv_counts[key] = conv_counts.get(key, 0) + 1
            forms.setdefault(key, {})
            forms[key][ent] = forms[key].get(ent, 0) + 1

    detected: dict[str, int] = {}
    for key, count in conv_counts.items():
        if count >= min_project:
            best_form = max(forms[key].items(), key=lambda kv: kv[1])[0]
            detected[best_form] = count
    return detected


# ── Phase 2: relevance filter ──────────────────────────────────────────────


def _conversation_text(conv: Conversation, *, cap: int = 4000) -> str:
    parts = [conv.title or ""]
    for t in conv.turns:
        parts.append(t.text or "")
    blob = "\n".join(parts)
    return blob[:cap]


def _relevance_text(conv: Conversation) -> str:
    """The conversation's *opening* — title + the first turn or two. Relevance
    is judged on what the conversation is *about*, not on an incidental work
    word buried deep in a long personal chat, which is why we don't scan the
    whole body here. Works for ChatGPT (first user turn) and Claude (the
    pre-written summary lands as the first turn)."""
    parts = [conv.title or ""]
    for t in conv.turns[:2]:
        parts.append((t.text or "")[:700])
    return "\n".join(parts)


def is_relevant(
    conv: Conversation, project_keys: set[str], *, work_vocab: set[str] | None = None
) -> tuple[bool, str | None]:
    """Is this conversation work worth keeping?

    Relevant when it mentions a detected project (returns that project's name),
    or matches the work vocabulary. Returns ``(relevant, matched_project)``.
    Everything else is personal noise.
    """
    vocab = work_vocab if work_vocab is not None else _WORK_VOCAB
    text = _relevance_text(conv).lower()

    # (a) A detected project entity — strongest signal, and we link to it.
    # Word-boundary matched so "ntl" never fires on "gently" and "contoso"
    # links only on a real mention.
    for key in project_keys:
        if key and _word_present(key, text):
            return True, key

    # (b) Work vocabulary anywhere in the conversation. Word-boundary matched
    # so short stems like "pr"/"api"/"atl" don't false-positive inside
    # "paprika"/"praha".
    for word in vocab:
        if _word_present(word, text):
            return True, None

    return False, None


def _word_present(term: str, text: str) -> bool:
    """True iff ``term`` appears in ``text`` on word boundaries (both already
    lowercased). Handles multi-word terms and Czech diacritics."""
    if not term:
        return False
    pat = _WORD_CACHE.get(term)
    if pat is None:
        pat = re.compile(r"(?<!\w)" + re.escape(term) + r"(?!\w)")
        _WORD_CACHE[term] = pat
    return pat.search(text) is not None


_WORD_CACHE: dict[str, "re.Pattern[str]"] = {}


# ── Project entities ──────────────────────────────────────────────────────


def _ensure_organization(session: Session):
    """The org to hang imported projects on — configured name, else the first
    org, else a freshly-created default. Never returns None."""
    from memee.config import settings
    from memee.storage.models import Organization

    org = session.query(Organization).filter_by(name=settings.org_name).first()
    if org is None:
        org = session.query(Organization).first()
    if org is None:
        org = Organization(name=settings.org_name)
        session.add(org)
        session.flush()
    return org


def ensure_project(
    session: Session,
    name: str,
    *,
    description: str = "",
    stack: list[str] | None = None,
    tags: list[str] | None = None,
) -> "object | None":
    """Upsert a Project by name within the active org. Returns the Project (or
    None if it could not be created). Idempotent — a second call updates the
    description if the row had none."""
    name = (name or "").strip()
    if not name:
        return None
    try:
        from memee.storage.models import Project

        org = _ensure_organization(session)
        proj = (
            session.query(Project)
            .filter_by(organization_id=org.id, name=name)
            .first()
        )
        if proj is None:
            proj = Project(
                organization_id=org.id,
                name=name,
                description=(description or None),
                tags=list(tags or []),
                stack=list(stack or []),
            )
            session.add(proj)
            session.flush()
        elif description and not (proj.description or "").strip():
            proj.description = description
            session.flush()
        return proj
    except Exception as exc:  # pragma: no cover — a broken link must not sink import
        logger.warning("ensure_project(%r) failed: %s", name, exc)
        return None


# ── Phase 1.5: known-project whitelist ────────────────────────────────────
#
# Frequency detection on 3,000 raw ChatGPT conversations cannot tell a real
# client (Contoso) from a recurring *news* topic (Rusko) or a game (BF6): all
# three recur, all three carry market / media / business vocabulary, so the
# professional-only filter waves them through. But a prior Claude import has
# already seeded the brain with the operator's REAL project list. That list is
# the ground truth, and this is where we read it and match against it.


def _known_project_names(
    session: Session, *, include_memory_entities: bool = True
) -> set[str]:
    """The set of REAL project names already in the brain — the whitelist.

    Primarily the :class:`Project` table (a prior Claude import seeds it with
    the operator's actual projects). Optionally augmented with the
    ``project:<name>`` entities already tagged on stored *professional*
    memories, so a project that produced a memory but no Project row still
    counts. Never raises — a read failure just yields fewer known names.
    """
    names: set[str] = set()
    try:
        from memee.storage.models import Project

        for (nm,) in session.query(Project.name).all():
            nm = (nm or "").strip()
            if nm:
                names.add(nm)
    except Exception:  # pragma: no cover — a broken read must not sink import
        pass

    if include_memory_entities:
        try:
            from memee.storage.models import Memory

            rows = (
                session.query(Memory.tags)
                .filter(Memory.realm == "professional")
                .all()
            )
            for (tags,) in rows:
                for t in (tags or []):
                    if isinstance(t, str) and t.startswith("project:"):
                        nm = t.split("project:", 1)[1].strip()
                        if nm:
                            names.add(nm)
        except Exception:  # pragma: no cover
            pass

    return names


def _match_known_project(entity: str, known_names) -> str | None:
    """Return the known project ``entity`` belongs to, or ``None``.

    Case-insensitive, word-boundary matching, with substring support for
    multi-word project names:

    * exact key match (``"ntl"`` ↔ ``"NTL"``);
    * the detected entity is a whole word inside the known name
      (``"contoso"`` ⊂ ``"Contoso Brand"``);
    * a *significant* token of the known name (not stoplisted, ≥3 chars, not a
      bare number) matches the detected entity (``"ATL"`` ↔ ``"ATL 360 kampaň"``).

    Ties are broken deterministically: an exact match wins outright, otherwise
    the alphabetically-first known name (so a bare ``"Contoso"`` maps to
    ``"Contoso Brand"`` rather than ``"Contoso PR"``/``"Contoso Polsko"``).
    """
    ekey = _entity_key(entity)
    if not ekey:
        return None
    best: str | None = None
    for kn in sorted(known_names):
        kkey = _entity_key(kn)
        if not kkey:
            continue
        if ekey == kkey:
            return kn
        # detected entity is a whole word inside the known name.
        if _word_present(ekey, kkey):
            if best is None:
                best = kn
            continue
        # a significant token of the known name matches the detected entity.
        for tok in kkey.split():
            if len(tok) < 3 or tok in _PROJECT_STOPLIST or tok.isdigit():
                continue
            if tok == ekey or _word_present(tok, ekey):
                if best is None:
                    best = kn
                break
    return best


def _restrict_to_known(
    detected: dict[str, int], known_names
) -> tuple[dict[str, int], set[str], dict[str, str]]:
    """Filter frequency-detected entities down to the known-project whitelist.

    Returns ``(kept_projects, entity_keys, display_names)`` where:

    * ``kept_projects`` — ``{known_name: aggregated_conversation_count}``: every
      detected entity that matched a known project, folded onto its canonical
      known name (so ``"Contoso"`` and ``"Contoso PR"`` detected entities both
      count toward their known projects).
    * ``entity_keys`` — the *detected* entity keys to match against conversation
      text (``"contoso"``, ``"ntl"``): kept so ``_assign_projects`` still links a
      conversation on the real word it uses, not the multi-word project name.
    * ``display_names`` — ``entity_key → canonical known name``, so a bucket
      surfaces under ``"Contoso Brand"`` even though it matched on ``"contoso"``.

    Everything that matched no known project is simply absent — discarded as
    noise, never minted as a Project.
    """
    kept: dict[str, int] = {}
    keys: set[str] = set()
    display: dict[str, str] = {}
    for name, count in detected.items():
        match = _match_known_project(name, known_names)
        if match is None:
            continue
        key = _entity_key(name)
        keys.add(key)
        display[key] = match
        kept[match] = kept.get(match, 0) + int(count)
    return kept, keys, display


# ── Adapter dispatch ──────────────────────────────────────────────────────


def load_conversations(source: str, path: str | None) -> list[Conversation]:
    """Dispatch to the right adapter and return its conversations."""
    from memee.engine.import_adapters import get_adapter

    adapter = get_adapter(source)
    return adapter(path)


# ── Memory write path (import edition) ────────────────────────────────────


def _import_agent(source: str) -> str:
    return f"import:{source}"


@dataclass
class _MemCandidate:
    """Duck-typed candidate for :func:`_record_memory_candidate` — the shape the
    transcript miner's ``Candidate`` exposes (title/content/tags/memory_type)."""

    title: str
    content: str
    memory_type: str = "lesson"
    tags: list[str] = field(default_factory=list)


def _record_memory_candidate(
    session: Session,
    candidate,
    *,
    source: str,
    conversation_id: str,
    project: str = "",
    active: bool = False,
) -> str:
    """Push one mined candidate through the gate and (maybe) store it.

    Returns one of ``recorded`` / ``merged`` / ``rejected`` / ``blocked``.
    Only writes when it returns ``recorded`` or ``merged``. The caller
    controls the transaction; this never commits (``commit=False`` on the
    gate helpers) so a whole conversation is one atomic unit.
    """
    from memee.engine.quality_gate import merge_duplicate, run_quality_gate
    from memee.provenance import stamp
    from memee.redaction import classify_sensitivity, redact_pii
    from memee.storage.audit import ACTION_RECORD, log_event
    from memee.storage.models import AntiPattern, Memory
    from memee.storage.realms import classify_realm, is_hard_blocked
    from memee.storage.staging import STATUS_ACTIVE, STATUS_STAGED
    from memee import plugins

    raw_title = candidate.title
    raw_content = candidate.content
    blob = f"{raw_title}\n{raw_content}"

    # 1. Hard blocklist — identity documents / credentials never stored.
    if is_hard_blocked(blob):
        return "blocked"

    # 2. Classify sensitivity + realm, then redact PII above the ceiling.
    sens = classify_sensitivity(blob)
    realm = classify_realm(blob)
    title = redact_pii(raw_title, level=sens)
    content = redact_pii(raw_content, level=sens)

    # 3. Quality gate (dedup at import source-multiplier 0.6).
    gate = run_quality_gate(
        session, title, content, candidate.tags, candidate.memory_type,
        source="import",
        # Bulk write path (an import can write thousands of rows in one
        # run) — skip the write-time embedding-cosine probe to keep it
        # cheap. The nightly dream cycle's _semantic_dedup_pass (now with
        # its own embedding backfill) is the backstop for cross-language/
        # paraphrase duplicates this path would otherwise miss.
        check_semantic=False,
    )

    if not gate.accepted and gate.merged:
        existing = session.get(Memory, gate.merged_id)
        if existing is not None:
            merge_duplicate(
                session, existing, content, candidate.tags,
                new_title=title, similarity=gate.dedup_similarity,
                commit=False,
            )
            return "merged"
        return "rejected"

    if not gate.accepted:
        return "rejected"

    memory = Memory(
        type=candidate.memory_type,
        title=title,
        content=content,
        tags=list(candidate.tags),
        confidence_score=gate.initial_confidence,
        source_type=gate.source_type,
        quality_score=gate.quality_score,
        status=STATUS_ACTIVE if active else STATUS_STAGED,
        realm=realm,
        sensitivity=sens,
    )
    stamp(
        memory,
        agent=_import_agent(source),
        session=conversation_id,
        default_agent=_import_agent(source),
    )
    # F1 classify (no-op here — realm/sensitivity already set) + F4 policy.
    plugins.call("on_record", memory)
    ok, _reason = plugins.check_write_allowed(memory, session)
    if not ok:
        return "rejected"

    session.add(memory)
    session.flush()

    from memee.engine.tag_index import sync_memory_tags
    sync_memory_tags(session, memory)

    if candidate.memory_type == "anti_pattern":
        session.add(AntiPattern(
            memory_id=memory.id,
            severity="medium",
            trigger=title,
            consequence="Imported from historical conversation; "
                        "consequence not yet recorded.",
            alternative="",
        ))

    if project:
        try:
            from memee.storage.models import Project, ProjectMemory
            from pathlib import Path as _Path

            abs_path = str(_Path(project).resolve())
            proj = session.query(Project).filter_by(path=abs_path).first()
            if proj is None:
                proj = session.query(Project).filter_by(name=project).first()
            if proj is not None:
                exists = session.query(ProjectMemory).filter_by(
                    project_id=proj.id, memory_id=memory.id).first()
                if exists is None:
                    session.add(ProjectMemory(project_id=proj.id, memory_id=memory.id))
        except Exception:  # pragma: no cover — a broken link must not sink the import
            pass

    log_event(
        session, ACTION_RECORD, memory,
        actor_agent=_import_agent(source), actor_session=conversation_id,
    )
    return "recorded"


# ── Episode idempotence ───────────────────────────────────────────────────


def _already_imported_conversations(session: Session, source: str) -> set[str]:
    """Conversation ids for which an episode already exists (idempotence).

    Episodes carry no ``source_agent``, so we stamp the importing actor and
    an ``import`` ref on each one and read them back here.
    """
    from memee.storage.models import Episode

    agent = _import_agent(source)
    seen: set[str] = set()
    try:
        rows = session.query(Episode).filter(Episode.actor == agent).all()
    except Exception:  # pragma: no cover
        return seen
    for ep in rows:
        for ref in (ep.refs or []):
            if isinstance(ref, dict) and ref.get("type") == "import":
                rid = ref.get("id")
                if rid:
                    seen.add(str(rid))
    return seen


# ── LLM / blob → memory recording ─────────────────────────────────────────


def _record_llm_extraction(
    session: Session,
    extraction,
    *,
    source: str,
    conversation_id: str,
    project_name: str,
    active: bool,
    summary: ImportSummary,
    create_episodes: bool = True,
) -> None:
    """Map one LLM :class:`Extraction` onto Memee (decisions/lessons →
    memories, facts → one episode). Respects the max-1-episode-per-conversation
    rule: all facts fold into a single episode. ``create_episodes=False`` keeps
    the personal Timeline untouched (facts are not written as an episode)."""
    tags_base = [t for t in [_source_tag(source), _project_tag(project_name)] if t]
    ctx = project_name or source

    for text in extraction.decisions:
        cand = _mk_candidate(
            text, memory_type="decision",
            tags=tags_base + ["decision", "import"], context=ctx,
        )
        _tally(summary, _record_memory_candidate(
            session, cand, source=source, conversation_id=conversation_id,
            project=project_name, active=active,
        ), kind="decision")

    for text in extraction.lessons:
        cand = _mk_candidate(
            text, memory_type="lesson",
            tags=tags_base + ["lesson", "import"], context=ctx,
        )
        _tally(summary, _record_memory_candidate(
            session, cand, source=source, conversation_id=conversation_id,
            project=project_name, active=active,
        ), kind="lesson")

    # Facts → a single project-scoped episode (never a firehose), and only
    # when episodes are opted in — a bulk import defaults to memories only.
    if extraction.facts and create_episodes:
        conv_ref = f"{source}:{conversation_id}"
        body = "\n".join(f"- {f}" for f in extraction.facts)
        title = _title_of(extraction.facts[0])
        if _record_episode(
            session, title, body,
            occurred_at=None, actor=_import_agent(source),
            conv_ref=conv_ref, project=project_name or "", commit=False,
        ):
            summary.episodes += 1
            summary.facts += len(extraction.facts)


def _import_memory_blob(
    session: Session,
    blob: str,
    *,
    source: str,
    active: bool,
    project_name: str,
    summary: ImportSummary,
    conversation_id: str = "memories",
) -> None:
    """Turn a curated Claude ``conversations_memory`` / ``project_memories``
    blob into a FEW consolidated professional memories — one per ``**Heading**``
    section, not one per paragraph. The blob is already Claude's curated summary;
    fragmenting it into ~150 tiny rows recreates the noise we're avoiding, so we
    keep each section whole (title = heading, body = the section) and cap both
    the number of sections and their size."""
    if not blob or not blob.strip():
        return
    tags_base = [t for t in [_source_tag(source), _project_tag(project_name)] if t]

    sections: list[tuple[str, str]] = []
    if project_name:
        # A per-project curated memory: keep it as ONE memory (the whole
        # background of that project), not one-per-section — that is the
        # reduction. Cap by *bytes* just under the dream auto-split threshold
        # (8 KB) so a single project background never later fragments — a
        # char cap of 8000 overshoots on multibyte (Czech) text and triggers
        # a split into parts.
        sections.append(
            (f"{project_name} — background", _clip_bytes(blob.strip(), 7800))
        )
    else:
        # The account-wide blob covers distinct topics (Work context, Personal
        # context, …) — split on top-level "**Heading**" so each becomes its
        # own memory; whole blob if it has no headings.
        parts = re.split(r"(?m)^\s*\*\*(.+?)\*\*\s*$", blob)
        if len(parts) >= 3:
            for i in range(1, len(parts) - 1, 2):
                head = parts[i].strip()
                body = parts[i + 1].strip()
                if body:
                    sections.append((head, f"{head}\n\n{body}"[:4000]))
        else:
            sections.append(("Work context", blob.strip()[:4000]))

    max_sections = 20
    for head, content in sections[:max_sections]:
        if len(content) < 60:  # skip a heading with almost no content
            continue
        title = head[:120]
        cand = _MemCandidate(
            title=title if len(title) >= 10 else (title + " — background"),
            content=content,
            memory_type="observation",
            tags=tags_base + ["profile", "import", "background"],
        )
        _tally(summary, _record_memory_candidate(
            session, cand, source=source, conversation_id=conversation_id,
            project=project_name, active=active,
        ), kind="fact")


def _mk_candidate(
    content_text: str, *, memory_type: str, tags: list[str], context: str = ""
) -> _MemCandidate:
    """Build a candidate whose content is guaranteed to add information beyond
    its title (the gate rejects title == content), so terse one-line LLM items
    still land."""
    title = _title_of(content_text)
    content = (content_text or "").strip()
    if content.lower() == title.lower():
        extra = f"\n\n(context: {context})" if context else \
            "\n\n(imported from historical conversation)"
        content = content + extra
    return _MemCandidate(
        title=title, content=content, memory_type=memory_type, tags=list(tags)
    )


def _title_of(text: str, limit: int = 120) -> str:
    """A title-shaped first clause of ``text`` (>=10 chars for the gate)."""
    head = re.split(r"(?<=[.!?])\s", (text or "").strip(), maxsplit=1)[0]
    head = re.sub(r"\s+", " ", head).strip(" .:-—")
    if len(head) > limit:
        head = head[: limit - 1].rsplit(" ", 1)[0] + "…"
    # The gate wants >=10 chars; pad from the fuller text if the clause is tiny.
    if len(head) < 10:
        head = re.sub(r"\s+", " ", (text or "").strip())[:limit]
    return head


def _source_tag(source: str) -> str:
    return f"import:{source}"


def _project_tag(name: str) -> str:
    return f"project:{name}".strip() if name else ""


def _tally(summary: ImportSummary, verdict: str, *, kind: str) -> None:
    if verdict == "recorded":
        if kind == "decision":
            summary.decisions += 1
        elif kind == "fact":
            summary.facts += 1
        else:
            summary.lessons += 1
    elif verdict == "merged":
        summary.deduped += 1
    elif verdict == "blocked":
        summary.hard_blocked += 1
    else:
        summary.skipped_noise += 1


# ── Source input loading (conversations + explicit projects + memory blob) ──


@dataclass
class ImportInputs:
    conversations: list[Conversation] = field(default_factory=list)
    # Explicit projects (Claude export): (name, description, prompt_template).
    explicit_projects: list[tuple[str, str, str]] = field(default_factory=list)
    # Curated memory blobs to fold into professional memories/profile facts.
    memory_blobs: list[tuple[str, str]] = field(default_factory=list)  # (project_name, text)


def _load_inputs(source: str, path: str | None) -> ImportInputs:
    """Load the conversations plus — for a full Claude data export — the
    explicit projects and curated memory blobs."""
    inputs = ImportInputs()

    if source == "claude" and path:
        from pathlib import Path

        from memee.engine.import_adapters import claude as claude_adapter

        p = Path(path)
        if p.is_dir() and (p / "projects").is_dir():
            # Full Claude data export: projects/, memories.json, conversations.json.
            inputs.explicit_projects = claude_adapter.load_projects(str(p))
            inputs.memory_blobs = claude_adapter.load_memory_blobs(str(p))

    inputs.conversations = load_conversations(source, path)
    return inputs


# ── Pipeline ──────────────────────────────────────────────────────────────


def run_import(
    source: str,
    path: str | None = None,
    *,
    commit: bool = False,
    active: bool = False,
    since: datetime | None = None,
    limit: int | None = None,
    project: str = "",
    use_llm: bool = False,
    min_project: int | None = None,
    projects_only: bool = False,
    cluster: bool = False,
    consolidate: bool = True,
    keep_noise: bool = False,
    granular: bool = False,
    group_by: str = "auto",
    match_known: bool | None = None,
    known_only: bool = False,
    llm_judge: bool | None = None,
    progress=None,
) -> ImportSummary:
    """Import one source's history into Memee, in three phases.

    * **Phase 1 — detect projects.** Frequency-count recurring entities
      (ChatGPT), or read the explicit project list (a full Claude export), and
      create :class:`Project` rows.
    * **Phase 2 — relevance filter.** Keep only conversations that mention a
      project or match the work vocabulary; the rest are personal noise and are
      skipped. This is what turns 3,000 chats into a few hundred.
    * **Phase 3 — extract.** With ``use_llm`` each relevant conversation is
      condensed by a local LLM into decisions/facts/lessons; otherwise the
      deterministic heuristics run — but only on the *relevant* conversations,
      one episode per conversation, so even the no-LLM path is far quieter.

    ``cluster=True`` adds **Tier 1 importance** on top of phase 1/2: every
    conversation is embedded with Memee's own local model and greedily grouped
    by cosine similarity (``engine/import_cluster``). This is a *complement* to
    frequency detection, not a replacement — the detected projects stand, and
    the clusters only refine the relevance verdict: a conversation with no
    detectable entity that nonetheless sits in a big recurring, work-anchored
    topic is *rescued* into the import, and a one-off that passed only on a
    generic work word but sits alone is *dropped* as noise. If embeddings are
    unavailable (model not downloaded / offline) clustering reports itself
    unavailable and the import runs exactly as it does without ``--cluster``.

    **Smart consolidated import** (``cluster=True`` and not ``granular``):
    instead of one episode per conversation, each *important* cluster folds
    into a **single** consolidated :class:`Memory` — title = cluster label,
    content = a structured fold of its members (or a one-call LLM synthesis
    with ``use_llm``), confidence scaled by cluster size, linked to a matching
    :class:`Project`. One-off noise (small/singleton clusters) is **dropped**
    by default, or kept as a low-confidence, short-half-life memory with
    ``keep_noise=True``. This is the 255-conversations → dozens-of-memories
    reduction. ``granular=True`` restores the legacy one-episode-per-
    conversation behaviour.

    **Grouping mode** (``group_by``, one of ``auto`` / ``project`` /
    ``cluster``): raw embedding clusters are great when a topic names no tidy
    entity, but on a source *without* explicit projects (ChatGPT) they often
    label themselves with junk — "Here", "NO", a stray name — while the
    frequency-detected projects (Contoso, NTL, Hartmann) are clean. So
    ``group_by="project"`` folds one memory **per detected project** instead of
    per embedding cluster: each relevant conversation is assigned to the
    strongest detected project it names, project-less conversations are dropped
    as noise (or folded into one "misc" bucket with ``keep_noise``), and no junk
    cluster is ever written. ``group_by="cluster"`` forces the embedding-cluster
    consolidation above. ``group_by="auto"`` (default) picks per-project when the
    detected projects cover at least ``import_project_group_min_coverage`` (30%)
    of the relevant conversations, and per-cluster otherwise. Project grouping
    needs no embedding model at all.

    ``consolidate=True`` (default) additionally runs a
    post-import brain-like reduction pass over the whole store (dream connect +
    dedup + lifecycle decay) — it degrades to a no-op if dream/embeddings are
    unavailable.

    ``commit=False`` (default) is a dry-run: nothing is written, the summary
    only counts. ``commit=True`` writes into the staging pen unless
    ``active=True``. ``projects_only=True`` creates the projects, prints them,
    and extracts nothing (a preview). ``progress`` is an optional callback
    ``(done, total)``.
    """
    from memee.engine.transcript import Turn as _TTurn, extract_candidates

    summary = ImportSummary(
        source=source, committed=commit, active=active, llm=use_llm
    )

    # Domain-agnostic importance: whether the LLM judge names/keeps clusters
    # (only meaningful with --llm). Resolve from config when the caller didn't
    # pin it explicitly.
    if llm_judge is None:
        from memee.config import settings as _ij_settings

        importance = str(
            getattr(_ij_settings, "import_importance", "auto")
        ).lower()
        llm_judge = bool(
            getattr(_ij_settings, "import_llm_judge", True)
        ) and importance != "size"

    # Whether this import may write personal-Timeline episodes. Default off:
    # bulk imports produce memories, not a firehose of conversation summaries.
    # ``granular`` is the explicit per-conversation opt-in, so it turns episodes
    # on regardless of the config default.
    from memee.config import settings as _ep_settings
    create_episodes = granular or bool(
        getattr(_ep_settings, "import_create_episodes", False)
    )

    inputs = _load_inputs(source, path)
    conversations = inputs.conversations

    # since / limit filtering.
    if since is not None:
        conversations = [
            c for c in conversations
            if c.started_at is None or _aware(c.started_at) >= since
        ]
    if limit is not None and limit >= 0:
        conversations = conversations[:limit]

    session = _open_session()

    # True only when projects were found by FREQUENCY detection (ChatGPT-style),
    # not handed to us explicitly (Claude export). Drives the no-embeddings
    # per-project consolidation fallback — an explicit-project source keeps its
    # own richer handling.
    frequency_detected = False

    # ── Phase 1: projects ──────────────────────────────────────────────
    if inputs.explicit_projects:
        # Claude export: projects are explicit, no detection needed.
        for name, descr, prompt_template in inputs.explicit_projects:
            proj = ensure_project(
                session, name, description=descr, tags=["import", source]
            )
            if proj is not None:
                summary.projects[name] = 0
                summary.projects_created += 1
                # The project brief itself is durable knowledge.
                brief = "\n\n".join(p for p in (descr, prompt_template) if p and p.strip())
                if brief.strip():
                    _import_memory_blob(
                        session, brief, source=source, active=active,
                        project_name=name, summary=summary,
                        conversation_id=f"project:{name}",
                    )
        detected_keys: set[str] = {_entity_key(n) for n in summary.projects}
        display_names = {_entity_key(n): n for n in summary.projects}
    else:
        detected = detect_projects(
            conversations, min_project=min_project,
            extra_stop=_user_name_stopwords(session),
        )
        frequency_detected = bool(detected)

        # ── Phase 1.5: known-project whitelist ─────────────────────────────
        # A prior Claude import seeds the brain with the operator's REAL
        # projects. When we have that list, restrict frequency detection to it:
        # a ChatGPT export then CONTINUES those projects instead of minting ~100
        # spurious ones from recurring news/game/travel entities that happen to
        # carry work vocabulary. Auto-on once the brain holds enough projects;
        # explicit --match-known / --no-match-known / --known-only override.
        known_names = _known_project_names(session)
        summary.known_projects = len(known_names)
        if known_only:
            match_known = True
        if match_known is None:
            from memee.config import settings as _mk_settings

            auto_ok = bool(getattr(_mk_settings, "import_match_known_projects", True))
            thresh = int(
                getattr(_mk_settings, "import_match_known_min_projects", 3)
            )
            match_known = bool(auto_ok and len(known_names) >= thresh)
        # No whitelist to apply on a clean brain, whatever the flags say.
        if match_known and not known_names:
            match_known = False
        summary.match_known = bool(match_known)

        if match_known:
            kept, detected_keys, display_names = _restrict_to_known(
                detected, known_names
            )
            summary.projects = dict(kept)
            summary.notes.append(
                f"known-project whitelist on: {len(known_names)} known projects, "
                f"kept {len(kept)} of {len(detected)} detected entities"
            )
        else:
            summary.projects = dict(detected)
            detected_keys = {_entity_key(n) for n in detected}
            display_names = {_entity_key(n): n for n in detected}

        # Create a Project row per KEPT bucket only — never for the discarded
        # noise entities. With the whitelist on the kept names already exist
        # (they came from the Project table), so ``projects_created`` counts
        # only genuinely new rows.
        from memee.storage.models import Project as _Project

        for name in summary.projects:
            existed = (
                session.query(_Project).filter_by(name=name).first() is not None
            )
            tags = ["import", source] + ([] if match_known else ["auto-detected"])
            if ensure_project(session, name, tags=tags) is not None and not existed:
                summary.projects_created += 1

    # Curated memory blobs (Claude memories.json) → professional memories +
    # profile facts. Do this before the noise filter — it's pure signal.
    profile_topics_set: set[str] = set()
    for proj_name, blob in inputs.memory_blobs:
        _import_memory_blob(
            session, blob, source=source, active=active,
            project_name=proj_name, summary=summary,
        )
        for topic, value in _profile_facts_from_prose(blob).items():
            if topic in profile_topics_set:
                continue
            if _set_profile_fact(session, topic, value, source=source, commit=False):
                summary.profile_facts += 1
                profile_topics_set.add(topic)

    # ── projects-only preview: stop here ───────────────────────────────
    if projects_only:
        summary.conversations = len(conversations)
        if commit:
            session.commit()
        else:
            session.rollback()
        return summary

    # ── Decide the consolidation grouping mode (auto / project / cluster) ──
    group_by = (group_by or "auto").lower()
    if group_by not in ("auto", "project", "cluster"):
        group_by = "auto"
    # ``--group-by cluster`` implies embedding clustering even without --cluster.
    if group_by == "cluster":
        cluster = True
    # The known-project whitelist implies per-project consolidation: if we have
    # the operator's real projects, fold ChatGPT history straight onto them.
    # Crucially, frequency-DETECTED projects also trigger consolidation on the
    # default (auto, no-flags) path — per-project grouping needs no embeddings —
    # so a fresh user with no local LLM and no prior whitelist still gets their
    # recurring work folded into memories, not just empty Project rows.
    consolidate_requested = (not granular) and (
        cluster or group_by == "project" or summary.match_known
        or frequency_detected
    )

    # Which relevant conversations name a detected project — drives both the
    # auto decision and the per-project grouping itself. Cheap (no embeddings).
    by_project, no_project_relevant, not_relevant = _assign_projects(
        conversations, summary.projects, detected_keys, display_names
    )
    project_covered = sum(len(v) for v in by_project.values())
    relevant_total = project_covered + len(no_project_relevant)
    coverage = (project_covered / relevant_total) if relevant_total else 0.0

    mode = ""
    if consolidate_requested:
        if group_by == "project":
            mode = "project"
        elif group_by == "cluster":
            mode = "cluster"
        else:  # auto — prefer clean per-project when projects cover enough.
            from memee.config import settings as _settings

            thresh = float(
                getattr(_settings, "import_project_group_min_coverage", 0.30)
            )
            # With the known-project whitelist active the detected entities are
            # already the operator's real projects, so always continue them
            # per-project rather than falling back to junk-labelled clusters.
            if summary.match_known and summary.projects:
                mode = "project"
            else:
                # Clean brain (no whitelist — e.g. a ChatGPT-only user who never
                # ran a Claude import). Importance must be domain-agnostic here:
                # per-project consolidation leans on frequency + work-vocab,
                # which over-fits marketing/engineering registers and would drop
                # a lawyer's or doctor's recurring matters. So prefer embedding
                # CLUSTERS — size = recurrence = importance in every field — and,
                # with --llm, let ``judge_cluster`` name and keep them. If the
                # embedding model is unavailable the cluster path degrades to the
                # granular relevance filter downstream. Frequency projects still
                # win only when the operator forces ``--group-by project``.
                mode = "cluster"

    # ── Group-by-project consolidation (no embeddings needed) ──────────────
    if mode == "project":
        # Work-vocab as a GATE (professional-only drop) survives only for the
        # narrow legacy case the parenthetical in the plan calls out: pure
        # FREQUENCY-detected projects, no whitelist, no LLM. With --llm the LLM
        # decides importance and with the whitelist the buckets are already the
        # operator's real projects — in both cases a recurring bucket is kept
        # regardless of whether it speaks marketing.
        professional_only = (not use_llm) and (not summary.match_known)
        _consolidate_by_project(
            session, by_project, no_project_relevant, not_relevant,
            conversations, summary,
            source=source, active=active, use_llm=use_llm,
            display_names=display_names, keep_noise=keep_noise,
            profile_topics_set=profile_topics_set, progress=progress,
            professional_only=professional_only,
        )
        summary.group_mode = "project"
        if commit:
            session.commit()
        else:
            session.rollback()
        session.close()
        if commit and consolidate:
            _run_reduction_pass(summary)
        return summary

    # ── Tier 1 importance: embedding clustering (optional) ─────────────
    # A complement to frequency detection: clusters refine the relevance
    # verdict below. Degrades to a no-op if embeddings are unavailable.
    conv_cluster: dict[str, object] = {}
    work_cluster_ids: set[int] = set()
    cresult = None
    if cluster:
        from memee.engine.import_cluster import cluster_conversations

        cresult = cluster_conversations(conversations)
        if not cresult.available:
            summary.notes.append(
                "embedding clustering unavailable, using frequency detection"
            )
        else:
            summary.clustered = True
            summary.cluster_topics = {c.label: c.size for c in cresult.important}
            summary.cluster_noise = cresult.noise_conversations
            conv_cluster = cresult.cluster_by_conversation()
            # A cluster is "work-anchored" when at least one of its members is
            # independently relevant — so rescuing its entity-less members can
            # never drag a big pile of recipes into the import.
            work_cluster_ids = _work_anchored_clusters(
                cresult, conversations, detected_keys
            )

    # Auto mode preferred clusters (domain-agnostic), but the embedding model
    # is unavailable. Rather than fall all the way back to the granular path —
    # which mines almost nothing from a simple Q&A history and would leave a
    # fresh user with detected projects but no memories — consolidate the
    # frequency-detected projects instead. Per-project grouping needs no
    # embeddings, so a no-LLM, no-embeddings, no-whitelist user still gets their
    # recurring work folded into memories.
    if (consolidate_requested and mode == "cluster" and not summary.clustered
            and summary.projects):
        professional_only = (not use_llm) and (not summary.match_known)
        _consolidate_by_project(
            session, by_project, no_project_relevant, not_relevant,
            conversations, summary,
            source=source, active=active, use_llm=use_llm,
            display_names=display_names, keep_noise=keep_noise,
            profile_topics_set=profile_topics_set, progress=progress,
            professional_only=professional_only,
        )
        summary.group_mode = "project"
        if commit:
            session.commit()
        else:
            session.rollback()
        session.close()
        if commit and consolidate:
            _run_reduction_pass(summary)
        return summary

    # ── Smart consolidated import: one memory per important cluster ─────
    # When clustering succeeded and the operator didn't ask for the legacy
    # granular mode, fold each important cluster into a single consolidated
    # memory and drop (or decay) the one-off noise. This is the reduction:
    # M conversations → N topic memories.
    consolidated_mode = (
        consolidate_requested and mode == "cluster" and summary.clustered
    )
    if consolidated_mode:
        _consolidate_import(
            session, conversations, cresult, summary,
            source=source, active=active, use_llm=use_llm,
            display_names=display_names, detected_keys=detected_keys,
            keep_noise=keep_noise, project=project,
            profile_topics_set=profile_topics_set, progress=progress,
            llm_judge=bool(llm_judge),
        )
        summary.group_mode = "cluster"
        if commit:
            session.commit()
        else:
            session.rollback()
        session.close()
        # Post-import brain-like reduction: connect + dedup + decay. Only over
        # a committed store, and only if not explicitly disabled.
        if commit and consolidate:
            _run_reduction_pass(summary)
        return summary

    already = _already_imported_conversations(session, source)
    import_agent = _import_agent(source)
    total = len(conversations)

    for idx, conv in enumerate(conversations):
        summary.conversations += 1

        # ── Phase 2: relevance ─────────────────────────────────────────
        relevant, matched_key = is_relevant(conv, detected_keys)

        # ── Tier 1 refinement: clusters adjust the relevance verdict ────
        if summary.clustered:
            c = conv_cluster.get(conv.id)
            if c is not None:
                if not relevant and c.is_important and id(c) in work_cluster_ids:
                    # (a) no obvious entity, but part of a big recurring topic.
                    relevant = True
                    matched_key = None
                    summary.cluster_rescued += 1
                elif relevant and matched_key is None and not c.is_important:
                    # (b) passed only on a generic work word, but a one-off.
                    relevant = False
                    summary.cluster_demoted += 1

        # Profile facts are low-noise and rare — mine them from every
        # conversation, relevant or not (this is how "my name is Tom" survives
        # a personal intro chat).
        turns = _cap_turns(conv.turns)
        for topic, value in _extract_profile_facts(turns).items():
            if topic in profile_topics_set:
                continue
            if _set_profile_fact(session, topic, value, source=source, commit=False):
                summary.profile_facts += 1
                profile_topics_set.add(topic)

        if not relevant:
            summary.noise_conversations += 1
            _tick(progress, idx + 1, total)
            continue
        summary.relevant += 1

        project_name = display_names.get(matched_key, "") if matched_key else (project or "")

        # ── Phase 3: extraction ────────────────────────────────────────
        if use_llm:
            from memee.engine import llm_extract

            extraction = llm_extract.extract(
                conv, known_projects=list(display_names.values()) or None
            )
            if extraction is None:
                # Endpoint down / unparseable — skip this one, don't crash.
                summary.notes.append(f"llm-skip:{conv.id}")
                _tick(progress, idx + 1, total)
                continue
            # An explicit project the model named wins over the entity match.
            if extraction.project:
                project_name = extraction.project
                ensure_project(session, project_name, tags=["import", source])
            _record_llm_extraction(
                session, extraction, source=source, conversation_id=conv.id,
                project_name=project_name, active=active, summary=summary,
                create_episodes=create_episodes,
            )
        else:
            # Heuristic path, now only over relevant conversations.
            t_turns = [
                _TTurn(role=t.role, text=t.text or "", index=i)
                for i, t in enumerate(turns)
            ]
            candidates = [
                c for c in extract_candidates(t_turns, project=project_name)
                if c.kind == "memory"
            ]
            for cand in candidates:
                _tally(summary, _record_memory_candidate(
                    session, cand, source=source, conversation_id=conv.id,
                    project=project_name, active=active,
                ), kind="lesson")

            # One episode per conversation — only when episodes are opted in.
            # By default a bulk import never touches the personal Timeline.
            conv_ref = f"{source}:{conv.id}"
            if create_episodes and conv_ref not in already:
                is_work, ep_title, ep_summary = _looks_like_work(
                    Conversation(conv.id, conv.title, conv.started_at, turns)
                )
                if is_work:
                    if _record_episode(
                        session, ep_title, ep_summary,
                        occurred_at=conv.started_at,
                        actor=import_agent, conv_ref=conv_ref,
                        project=project_name or "", commit=False,
                    ):
                        summary.episodes += 1
                        already.add(conv_ref)
                    else:
                        summary.hard_blocked += 1

        _tick(progress, idx + 1, total)

    if commit:
        session.commit()
    else:
        session.rollback()

    return summary


def _consolidated_title(label: str, size: int) -> str:
    """A title for a consolidated cluster memory. Keeps the cluster *label* as
    the recognisable head (Contoso, NTL, Claude Code) and only pads a short label
    to clear the gate's ≥10-char minimum — cleanly (" — notes"), not with the
    old clunky "imported topic" suffix."""
    t = re.sub(r"\s+", " ", (label or "topic").strip())
    if len(t) < 10:
        t = f"{t} — notes"
    return t


def _cluster_is_work(text: str) -> bool:
    """True if a consolidated cluster reads as work (matches the work vocab).

    A *hint* only — it nudges realm toward professional. It is deliberately NOT
    a keep/drop gate: a recurring cluster with no marketing/engineering words
    (a legal case, a patient thread, a tax matter) is still important. Word-
    boundary so 'pr' doesn't fire on 'paprika'."""
    low = (text or "").lower()
    return any(re.search(rf"\b{re.escape(w)}\b", low) for w in _WORK_VOCAB)


def _cluster_realm(
    label: str,
    content: str,
    project_name: str,
    *,
    verdict_kind: str | None = None,
) -> str:
    """Domain-agnostic realm for a consolidated cluster/topic memory.

    Priority: a detected/linked project or an LLM ``kind == "project"`` is
    professional; otherwise defer to :func:`classify_realm` on the actual text
    (it defaults professional but flips to personal on personal-life markers —
    family, home, birthdays). ``_cluster_is_work`` is folded in only as a hint
    that keeps a work-vocab cluster professional even if the classifier would
    have defaulted it anyway. Crucially, a recurring cluster is NEVER forced
    into the personal realm merely for lacking marketing words.
    """
    from memee.storage.realms import classify_realm

    if project_name or verdict_kind == "project":
        # A frequency-"detected project" can actually be a personal proper noun
        # — a partner's or friend's name recurring across wedding/holiday/family
        # chats. Respect a positive personal-life signal even here so private
        # life doesn't get filed (and shared) as work; only genuine work stays
        # professional.
        if classify_realm(f"{label}\n{content}") == "personal":
            return "personal"
        return "professional"
    base = classify_realm(f"{label}\n{content}")
    # classify_realm returns professional / project / personal; only a positive
    # personal-life signal drops a recurring cluster out of the work realm.
    return "personal" if base == "personal" else "professional"


def _llm_synthesize_cluster(
    label: str,
    members: list[tuple[str, str]],
    *,
    known_projects: list[str] | None,
) -> str:
    """One LLM call to condense a whole cluster into a project summary.

    Builds a synthetic conversation from the members' titles + summaries and
    asks ``llm_extract`` for the durable decisions/facts/lessons, then folds
    them into a single structured memory body. Returns "" on any LLM failure
    (endpoint down / unparseable) so the caller falls back to the deterministic
    fold — the import never depends on a model being up.
    """
    from memee.engine import llm_extract

    turns: list[Turn] = []
    for m_title, m_summary in members:
        blob = (m_title or "").strip()
        if m_summary:
            blob = (blob + "\n" + m_summary).strip()
        if blob:
            turns.append(Turn(role="user", text=blob[:1000]))
    synth = Conversation(id=f"cluster:{label}", title=label, turns=turns)

    extraction = llm_extract.extract(synth, known_projects=known_projects)
    if extraction is None or extraction.is_empty():
        return ""

    lines = [
        f'Consolidated topic "{label}" — synthesis of {len(members)} '
        f"conversations imported from history."
    ]

    def _section(head: str, items: list[str]) -> None:
        if items:
            lines.append("")
            lines.append(f"{head}:")
            for it in items:
                lines.append(f"- {it}")

    _section("Key decisions", extraction.decisions)
    _section("Key facts", extraction.facts)
    _section("Lessons", extraction.lessons)
    return "\n".join(lines).strip()


def _assign_projects(
    conversations: list[Conversation],
    projects_display: dict[str, int],
    detected_keys: set[str],
    display_names: dict[str, str],
) -> tuple[dict[str, list[Conversation]], list[Conversation], list[Conversation]]:
    """Assign each conversation to the STRONGEST detected project it names.

    Returns ``(by_project, no_project_relevant, not_relevant)``:

    * ``by_project`` — ``{display_name: [Conversation, …]}``. A conversation
      whose opening (title + first turns) names one or more detected projects is
      bucketed to the *strongest* one (highest frequency-detection count; a
      conversation can mention several, the biggest client wins).
    * ``no_project_relevant`` — relevant via the work vocabulary but naming no
      detected project.
    * ``not_relevant`` — personal noise.

    Pure and embedding-free: it reuses the same opening probe and word-boundary
    match as :func:`is_relevant`, so a project links only on a real mention.
    """
    # Frequency-detection strength per project key (Claude's explicit projects
    # carry count 0 → ties broken by key, which is fine and deterministic).
    strength = {_entity_key(name): int(cnt) for name, cnt in projects_display.items()}
    by_project: dict[str, list[Conversation]] = {}
    no_project_relevant: list[Conversation] = []
    not_relevant: list[Conversation] = []

    for conv in conversations:
        text = _relevance_text(conv).lower()
        present = [k for k in detected_keys if k and _word_present(k, text)]
        if present:
            best = max(present, key=lambda k: (strength.get(k, 0), k))
            name = display_names.get(best, best)
            by_project.setdefault(name, []).append(conv)
            continue
        relevant, _ = is_relevant(conv, detected_keys)
        (no_project_relevant if relevant else not_relevant).append(conv)

    return by_project, no_project_relevant, not_relevant


def _consolidate_by_project(
    session: Session,
    by_project: dict[str, list[Conversation]],
    no_project_relevant: list[Conversation],
    not_relevant: list[Conversation],
    conversations: list[Conversation],
    summary: ImportSummary,
    *,
    source: str,
    active: bool,
    use_llm: bool,
    display_names: dict[str, str],
    keep_noise: bool,
    profile_topics_set: set[str],
    progress,
    professional_only: bool | None = None,
) -> None:
    """Fold each DETECTED PROJECT into ONE consolidated memory.

    The per-project counterpart of :func:`_consolidate_import`: instead of
    grouping by embedding cluster (which on raw ChatGPT data mislabels itself
    "Here"/"NO"/a stray name), it groups by the clean, frequency-detected
    project each relevant conversation names. Title = the project name, realm =
    professional (a named client/project is work), confidence scales with the
    number of conversations, and the memory is linked to its :class:`Project`.

    Project-less conversations are **dropped** as noise by default; with
    ``keep_noise`` the work-looking, project-less *relevant* ones fold into a
    single low-confidence "misc" bucket (never a per-conversation firehose,
    never a junk cluster).
    """
    from memee.config import settings
    from memee.engine.import_cluster import cluster_confidence, fold_cluster_content

    if professional_only is None:
        professional_only = bool(
            getattr(settings, "import_projects_professional_only", True)
        )
    summary.consolidated = True
    summary.conversations = len(conversations)
    min_cluster = max(2, int(getattr(settings, "import_min_cluster", 3)))
    total = len(conversations)

    # Profile facts across every conversation (cheap, high-signal). Also drives
    # progress, mirroring the cluster path.
    for done, conv in enumerate(conversations, start=1):
        turns = _cap_turns(conv.turns)
        for topic, value in _extract_profile_facts(turns).items():
            if topic in profile_topics_set:
                continue
            if _set_profile_fact(session, topic, value, source=source, commit=False):
                summary.profile_facts += 1
                profile_topics_set.add(topic)
        _tick(progress, done, total)

    known = list(display_names.values()) or None

    # Detected buckets skipped by the professional-only realm gate. Tracked
    # separately because the project-less tally below is a plain assignment that
    # would otherwise clobber a running total.
    projects_dropped = 0

    # One memory per detected project, largest first for a stable, readable run.
    for name in sorted(by_project, key=lambda n: (-len(by_project[n]), n)):
        convs = by_project[name]
        members: list[tuple[str, str]] = []
        for cv in convs:
            _is_work, m_title, m_summary = _looks_like_work(cv)
            members.append((m_title or (cv.title or ""), m_summary or ""))
        size = len(convs)

        # Work-anchoring is judged from the SOURCE (name + member titles/
        # summaries), not the LLM's terse phrasing.
        work_text = f"{name}\n" + "\n".join(
            f"{t} {s}" for t, s in members
        )
        # A detected/named project is a work concept → professional. When the
        # gate off (the --llm or whitelist paths) a bucket that reads personal by
        # content stays personal — never forced professional just for lacking
        # marketing words.
        realm_override = _cluster_realm(name, work_text, name)

        # ``professional_only`` (the conservative no-LLM/no-whitelist path) keeps
        # ONLY professional-realm buckets. The judgement is now the REALM, not an
        # English/Czech work-vocabulary match — a FREQUENCY-detected project
        # recurred ≥ min_project times, so that recurrence IS the work signal and
        # a German lawyer's or Spanish doctor's real clients are no longer
        # silently discarded for having no English marketing words. A genuine
        # personal entity (a partner's name across wedding chats) classifies
        # personal and is skipped from a professional-only import — kept private,
        # never leaked as professional.
        if professional_only and realm_override == "personal":
            projects_dropped += size
            continue

        content = ""
        if use_llm:
            content = _llm_synthesize_cluster(name, members, known_projects=known)
        if not content:
            content = fold_cluster_content(name, members, size)

        title = _consolidated_title(name, size)
        tags = [
            t for t in (
                _source_tag(source), _project_tag(name),
                "consolidated", "project", "import",
            ) if t
        ]
        verdict, _mem = _record_consolidated_memory(
            session, title, content, tags,
            source=source, conversation_id=f"project:{_entity_key(name)}",
            project=name, active=active,
            confidence=cluster_confidence(size, min_cluster),
            evidence=size, realm_override=realm_override,
        )
        if verdict == "recorded":
            summary.consolidated_memories += 1
            summary.consolidated_projects.append(name)
            summary.consolidated_from += size
        elif verdict == "merged":
            summary.deduped += 1
            summary.consolidated_from += size
        elif verdict == "blocked":
            summary.hard_blocked += 1

    # Project-less conversations. Default: drop. --keep-noise: fold the
    # work-looking, project-less *relevant* ones into ONE "misc" bucket.
    total_noise = len(no_project_relevant) + len(not_relevant)
    if keep_noise and no_project_relevant:
        members = []
        for cv in no_project_relevant:
            _is_work, m_title, m_summary = _looks_like_work(cv)
            members.append((m_title or (cv.title or ""), m_summary or ""))
        content = fold_cluster_content("misc", members, len(members))
        hl = float(getattr(settings, "import_noise_half_life", 3.0))
        tags = [t for t in (_source_tag(source), "misc", "noise", "import") if t]
        verdict, _m = _record_consolidated_memory(
            session, "Misc — uncategorised imported notes", content, tags,
            source=source, conversation_id=f"{source}:misc",
            project="", active=active,
            confidence=0.15, evidence=1, half_life=hl,
            memory_type="observation",
        )
        if verdict == "recorded":
            summary.noise_kept = len(no_project_relevant)
        elif verdict == "merged":
            summary.deduped += 1
        summary.noise_dropped = max(0, total_noise - summary.noise_kept) + projects_dropped
    else:
        summary.noise_dropped = total_noise + projects_dropped


def _consolidate_import(
    session: Session,
    conversations: list[Conversation],
    cresult,
    summary: ImportSummary,
    *,
    source: str,
    active: bool,
    use_llm: bool,
    display_names: dict[str, str],
    detected_keys: set[str],
    keep_noise: bool,
    project: str,
    profile_topics_set: set[str],
    progress,
    llm_judge: bool = False,
) -> None:
    """Fold each important cluster into ONE consolidated memory; drop (or, with
    ``keep_noise``, decay) the one-off noise.

    Reduction, not a firehose: N important clusters → N memories, instead of
    one episode per conversation. Profile facts are still mined from every
    conversation (cheap, high-signal). Confidence scales with cluster size so a
    big recurring topic starts higher on the maturation curve; a matching
    Project link is added when the label names a detected/explicit project.
    """
    from memee.config import settings
    from memee.engine.import_cluster import (
        cluster_confidence,
        fold_cluster_content,
        is_junk_label,
    )

    summary.consolidated = True
    summary.conversations = len(conversations)
    min_cluster = max(2, int(getattr(settings, "import_min_cluster", 3)))
    by_id = {c.id: c for c in conversations}
    total = len(conversations)

    # Profile facts across every conversation — relevant or not (this is how
    # "my name is Tom" survives a personal intro chat), same as the granular
    # path. Doubles as the progress driver.
    for done, conv in enumerate(conversations, start=1):
        turns = _cap_turns(conv.turns)
        for topic, value in _extract_profile_facts(turns).items():
            if topic in profile_topics_set:
                continue
            if _set_profile_fact(session, topic, value, source=source, commit=False):
                summary.profile_facts += 1
                profile_topics_set.add(topic)
        _tick(progress, done, total)

    known = list(display_names.values()) or None

    # One memory per important cluster.
    for c in cresult.important:
        convs = [by_id[cid] for cid in c.conversation_ids if cid in by_id]
        if not convs:
            continue

        members: list[tuple[str, str]] = []
        for cv in convs:
            _is_work, m_title, m_summary = _looks_like_work(cv)
            members.append((m_title or (cv.title or ""), m_summary or ""))

        label = c.label
        # ── Domain-agnostic keep/name (size already made it "important") ─────
        # With --llm, an LLM judge reads the cluster and decides coherence +
        # a human, domain-appropriate name (works for any field); without it,
        # a cluster whose label is pure junk (a bag of stop-words, the "topic"
        # fallback) is dropped. Neither path uses work-vocab as the gate — a
        # recurring legal/medical/finance cluster is kept the same as a
        # marketing one.
        verdict = None
        if use_llm and llm_judge:
            from memee.engine import llm_extract

            verdict = llm_extract.judge_cluster(members, hint_label=label)
        if verdict is not None:
            if not verdict.is_important or verdict.kind == "noise":
                summary.noise_dropped += c.size
                continue
            if verdict.name:
                label = verdict.name
        elif is_junk_label(label):
            summary.noise_dropped += c.size
            continue

        key = _entity_key(label)
        # Link to a matching project: the whole label, else any of its tokens.
        project_name = display_names.get(key, "")
        if not project_name:
            for tok in label.split():
                project_name = display_names.get(_entity_key(tok), "")
                if project_name:
                    break
        if not project_name:
            project_name = project or ""

        content = ""
        if use_llm:
            content = _llm_synthesize_cluster(label, members, known_projects=known)
        if not content:
            content = fold_cluster_content(label, members, c.size)

        title = _consolidated_title(label, c.size)
        # Realm (domain-agnostic): a cluster linked to a detected project, or
        # that the LLM judged a "project", is professional; otherwise fall back
        # to the content classifier (which defaults professional but flips to
        # personal on personal-life markers — family, home, birthdays). Work-
        # vocab is only a hint that nudges toward professional, never the sole
        # criterion — a recurring topic with no marketing words is no longer
        # forced into the personal realm.
        realm_override = _cluster_realm(
            label, content, project_name,
            verdict_kind=(verdict.kind if verdict is not None else None),
        )
        tags = [
            t for t in (
                _source_tag(source), _project_tag(project_name),
                "consolidated", "import",
            ) if t
        ]

        verdict, _mem = _record_consolidated_memory(
            session, title, content, tags,
            source=source, conversation_id=f"cluster:{key or label}",
            project=project_name, active=active,
            confidence=cluster_confidence(c.size, min_cluster),
            evidence=c.size, realm_override=realm_override,
        )
        if verdict == "recorded":
            summary.consolidated_memories += 1
            summary.consolidated_projects.append(label)
            summary.consolidated_from += c.size
        elif verdict == "merged":
            summary.deduped += 1
            summary.consolidated_from += c.size
        elif verdict == "blocked":
            summary.hard_blocked += 1

    # One-off noise. Default: drop (never written). --keep-noise: store as a
    # low-confidence memory with a short half-life so the lifecycle decay ages
    # it out fast unless it later proves useful.
    total_noise = int(cresult.noise_conversations)
    if keep_noise:
        hl = float(getattr(settings, "import_noise_half_life", 3.0))
        for c in cresult.clusters:
            if c.is_important:
                continue
            for cid in c.conversation_ids:
                cv = by_id.get(cid)
                if cv is None:
                    continue
                is_work, m_title, m_summary = _looks_like_work(cv)
                if not is_work:
                    continue
                tags = [t for t in (_source_tag(source), "noise", "import") if t]
                verdict, _m = _record_consolidated_memory(
                    session, m_title, (m_summary or m_title), tags,
                    source=source, conversation_id=f"{source}:{cv.id}",
                    project="", active=active,
                    confidence=0.15, evidence=1, half_life=hl,
                    memory_type="observation",
                )
                if verdict == "recorded":
                    summary.noise_kept += 1
                elif verdict == "merged":
                    summary.deduped += 1
        summary.noise_dropped = max(0, total_noise - summary.noise_kept)
    else:
        summary.noise_dropped = total_noise


def _record_consolidated_memory(
    session: Session,
    title: str,
    content: str,
    tags: list[str],
    *,
    source: str,
    conversation_id: str,
    project: str = "",
    active: bool = False,
    confidence: float,
    evidence: int,
    half_life: float | None = None,
    memory_type: str = "pattern",
    realm_override: str | None = None,
) -> tuple[str, "object | None"]:
    """Record one consolidated (cluster/topic) memory through the full write
    discipline, returning ``(verdict, memory_or_None)``.

    Same gate/redaction/provenance path as :func:`_record_memory_candidate`,
    but (a) returns the row so the caller can read it back, and (b) seeds the
    Beta posterior from ``(confidence, evidence=cluster_size)`` — a bigger
    recurring topic starts more confident *and* less uncertain, mirroring how
    the engine encodes accumulated validations. ``validation_count`` is left at
    zero: cluster size is soft evidence, never the hard cross-project
    validations that mint ``validated``/``canon``.
    """
    from memee.engine.import_cluster import seed_confidence_evidence
    from memee.engine.quality_gate import merge_duplicate, run_quality_gate
    from memee.provenance import stamp
    from memee.redaction import classify_sensitivity, redact_pii
    from memee.storage.audit import ACTION_RECORD, log_event
    from memee.storage.models import Memory
    from memee.storage.realms import classify_realm, is_hard_blocked
    from memee.storage.staging import STATUS_ACTIVE, STATUS_STAGED
    from memee import plugins

    blob = f"{title}\n{content}"
    if is_hard_blocked(blob):
        return "blocked", None

    sens = classify_sensitivity(blob)
    realm = realm_override or classify_realm(blob)
    safe_title = redact_pii(title, level=sens)
    safe_content = redact_pii(content, level=sens)

    gate = run_quality_gate(
        session, safe_title, safe_content, tags, memory_type, source="import",
        # See the matching comment on the other run_quality_gate call in
        # this module: bulk import path, semantic check left to dream.
        check_semantic=False,
    )

    if not gate.accepted and gate.merged:
        existing = session.get(Memory, gate.merged_id)
        if existing is not None:
            merge_duplicate(
                session, existing, safe_content, tags,
                new_title=safe_title, similarity=gate.dedup_similarity,
                commit=False,
            )
            return "merged", existing
        return "rejected", None

    if not gate.accepted:
        return "rejected", None

    memory = Memory(
        type=memory_type,
        title=safe_title,
        content=safe_content,
        tags=list(tags),
        source_type=gate.source_type,
        quality_score=gate.quality_score,
        status=STATUS_ACTIVE if active else STATUS_STAGED,
        realm=realm,
        sensitivity=sens,
    )
    # Size-scaled confidence: seed the posterior so a big recurring topic has a
    # head start toward maturation (never a free ride to canon).
    seed_confidence_evidence(memory, confidence, evidence)
    if half_life is not None:
        memory.half_life = float(half_life)

    stamp(
        memory,
        agent=_import_agent(source),
        session=conversation_id,
        default_agent=_import_agent(source),
    )
    plugins.call("on_record", memory)
    ok, _reason = plugins.check_write_allowed(memory, session)
    if not ok:
        return "rejected", None

    session.add(memory)
    session.flush()

    from memee.engine.tag_index import sync_memory_tags
    sync_memory_tags(session, memory)

    if project:
        try:
            from memee.storage.models import Project, ProjectMemory
            from pathlib import Path as _Path

            abs_path = str(_Path(project).resolve())
            proj = session.query(Project).filter_by(path=abs_path).first()
            if proj is None:
                proj = session.query(Project).filter_by(name=project).first()
            if proj is not None:
                exists = session.query(ProjectMemory).filter_by(
                    project_id=proj.id, memory_id=memory.id).first()
                if exists is None:
                    session.add(ProjectMemory(project_id=proj.id, memory_id=memory.id))
        except Exception:  # pragma: no cover — a broken link must not sink import
            pass

    log_event(
        session, ACTION_RECORD, memory,
        actor_agent=_import_agent(source), actor_session=conversation_id,
    )
    return "recorded", memory


def _prune_orphan_project_links() -> None:
    """Drop ``project_memories`` rows whose project no longer exists.

    Earlier import runs could leave links pointing at projects that were later
    removed (junk-project cleanup). Without an ``ON DELETE CASCADE`` those rows
    survive and re-attach to whichever project id they held, which is what made
    a handful of generic memories appear under every project. Pruning orphans
    each import keeps the per-project view showing only its own memories.
    """
    try:
        from memee.storage.models import Project, ProjectMemory

        session = _open_session()
        try:
            valid = {pid for (pid,) in session.query(Project.id).all()}
            orphans = [
                link for link in session.query(ProjectMemory).all()
                if link.project_id not in valid
            ]
            for link in orphans:
                session.delete(link)
            if orphans:
                session.commit()
        finally:
            session.close()
    except Exception:  # pragma: no cover — maintenance must never sink import
        pass


def _run_reduction_pass(summary: ImportSummary) -> None:
    """Post-import brain-like organisation/reduction, reusing existing engines.

    Runs one dream cycle (:func:`dream.run_dream_cycle`), which already chains
    the reduction we want: propagate + auto-connect related memories + fold
    semantic duplicates across clusters + apply the lifecycle aging/decay pass
    (so ``--keep-noise`` memories age out) + promote the matured ones. No new
    consolidation algorithm — just the machinery Memee already ships. Degrades
    to a recorded note if dream/embeddings are unavailable; never sinks the
    import (which is already committed by this point).
    """
    _prune_orphan_project_links()
    try:
        from memee.engine.dream import run_dream_cycle

        session = _open_session()
        try:
            stats = run_dream_cycle(session)
        finally:
            session.close()
        summary.reduction_ran = True
        summary.reduction_stats = {
            "connections_created": stats.get("connections_created", 0),
            "semantic_duplicates_merged": stats.get("semantic_duplicates_merged", 0),
            "promotions_applied": stats.get("promotions_applied", 0),
            "aging": stats.get("aging", {}),
        }
    except Exception as exc:  # pragma: no cover — reduction is best-effort
        summary.notes.append(f"consolidation reduction skipped: {exc}")


def _work_anchored_clusters(cresult, conversations, detected_keys) -> set[int]:
    """``id()`` of every important cluster with ≥1 independently-relevant member.

    Rescuing an entity-less conversation into the import is only safe when its
    cluster is demonstrably about work — i.e. some other member already matched
    a detected project or the work vocabulary on its own. This ties the rescue
    to a real work signal and stops a big personal cluster (recipes, jokes)
    from being pulled in wholesale.
    """
    by_id = {c.id: c for c in conversations}
    anchored: set[int] = set()
    for c in cresult.clusters:
        if not c.is_important:
            continue
        for cid in c.conversation_ids:
            conv = by_id.get(cid)
            if conv is None:
                continue
            rel, _ = is_relevant(conv, detected_keys)
            if rel:
                anchored.add(id(c))
                break
    return anchored


def _tick(progress, done, total) -> None:
    if progress is not None:
        try:
            progress(done, total)
        except Exception:  # pragma: no cover
            pass


# ── Profile facts from third-person curated prose (Claude memories.json) ────

# Domain- and language-neutral. A curated third-person bio leads with the
# subject and states role/employer/place with common markers. These must work
# for a lawyer in London, a doctor in Berlin, or a marketer in Prague — never
# hardcode one person or domain. Kept conservative so they don't mint garbage.
_ROLE_WORDS = (
    r"CEO|CTO|CFO|COO|CMO|founder|co-founder|owner|partner|president|"
    r"director|manager|lead|head|principal|chief|"
    r"engineer|developer|designer|architect|scientist|researcher|analyst|"
    r"lawyer|attorney|solicitor|doctor|physician|surgeon|nurse|dentist|"
    r"accountant|auditor|consultant|advisor|professor|teacher|lecturer|"
    r"marketer|journalist|editor|writer|photographer|chef|"
    r"ředitel|jednatel|manažer|vedoucí|právník|advokát|lékař|účetní|učitel"
)
_PROSE_FACT_PATTERNS: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    # Subject leads the bio: "Jane Smith is a…", "Dr. Ada Byron leads…",
    # "Ondřej Hartmann je…". 1–3 capitalised tokens before a linking verb.
    (
        "name",
        re.compile(
            r"\b([A-ZÀ-Ž][\wÀ-ž'’.\-]+(?:\s+[A-ZÀ-Ž][\wÀ-ž'’.\-]+){0,2})\s+"
            r"(?:is|was|works|leads|serves|runs|heads|founded|"
            r"je|byl|pracuje|vede|řídí)\b"
        ),
    ),
    # Employer after a role/affiliation marker: "CEO of Acme", "works at
    # Globex", "attorney at Dewey & Co", "ředitel ve firmě Acme".
    (
        "company",
        re.compile(
            r"\b(?:of|at|for|with|ve|v|u|ve firmě|ve společnosti)\s+"
            r"([A-ZÀ-Ž][\wÀ-ž.\-&]+(?:\s+[A-ZÀ-Ž][\wÀ-ž.\-&]+){0,2})"
        ),
    ),
    ("role", re.compile(rf"\b({_ROLE_WORDS})\b", re.IGNORECASE)),
    (
        "location",
        re.compile(
            r"\b(?:based in|lives in|living in|located in|resides in|"
            r"bydlí v|žije v|sídlí v)\s+([A-ZÀ-Ž][\wÀ-ž.\-]+)"
        ),
    ),
)


def _profile_facts_from_prose(blob: str) -> dict[str, str]:
    """Best-effort profile facts from a curated third-person bio blob."""
    facts: dict[str, str] = {}
    text = blob or ""
    for topic, pat in _PROSE_FACT_PATTERNS:
        if topic in facts:
            continue
        m = pat.search(text)
        if m:
            value = m.group(1)
            # Cut at a sentence boundary so "CEO of Vertex Advisory. He also…"
            # yields "Vertex Advisory", not "Vertex Advisory. He".
            value = re.split(r"\.\s|\s—|\s–", value)[0]
            value = value.strip().strip(".,;:!?—-– ")
            if value:
                facts[topic] = value
    return facts


# ── Small internals ───────────────────────────────────────────────────────


def _clip_bytes(text: str, max_bytes: int) -> str:
    """Truncate ``text`` so its UTF-8 length is ≤ ``max_bytes``, on a char
    boundary. Unlike a char slice, this bounds the actual byte size — what the
    downstream size-discipline cap measures."""
    raw = (text or "").encode("utf-8")
    if len(raw) <= max_bytes:
        return text or ""
    return raw[:max_bytes].decode("utf-8", "ignore")


def _open_session() -> Session:
    from memee.storage.database import get_session, init_db

    return get_session(init_db())


def _aware(dt: datetime) -> datetime:
    """Coerce a naive datetime to UTC-aware for comparison with ``--since``."""
    from datetime import timezone

    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _cap_turns(turns: list[Turn]) -> list[Turn]:
    """Bound the prose mined per conversation (title/summary stay intact)."""
    capped: list[Turn] = []
    for turn in turns[:MAX_TURNS_PER_CONVERSATION]:
        text = turn.text or ""
        if len(text) > MAX_TURN_CHARS:
            text = text[:MAX_TURN_CHARS]
        capped.append(Turn(role=turn.role, text=text, ts=turn.ts))
    return capped


def _record_episode(
    session, title, summary, *, occurred_at, actor, conv_ref, project, commit,
) -> bool:
    """Record one imported episode. Returns False iff hard-blocked."""
    from memee.engine.episodes import record_episode

    try:
        record_episode(
            session, title, summary,
            occurred_at=occurred_at,
            actor=actor,
            project=project or None,
            refs=[{"type": "import", "id": conv_ref}],
            commit=commit,
        )
        return True
    except ValueError:
        # Hard-blocked content (or an empty title) — skip, don't sink the run.
        return False


def _set_profile_fact(session, topic, value, *, source, commit) -> bool:
    """Upsert one profile fact. Returns False iff hard-blocked."""
    from memee.engine.profile import set_fact

    try:
        set_fact(
            session, topic, value,
            source=_import_agent(source), commit=commit,
        )
        return True
    except ValueError:
        return False


# ── Rollback (used by `memee forget --source`) ────────────────────────────


def forget_by_source(
    session: Session,
    prefix: str,
    *,
    purge: bool = False,
    reason: str = "",
) -> dict:
    """Deprecate (or ``purge``) every memory whose ``source_agent`` starts with
    ``prefix`` — the wholesale rollback of an import.

    Returns ``{"matched": int, "deprecated": int, "purged": int}``.
    """
    from memee.engine.lifecycle import deprecate_memory, purge_memory
    from memee.storage.audit import ACTION_DELETE, content_hash, log_event
    from memee.storage.models import Memory

    matched = (
        session.query(Memory)
        .filter(Memory.source_agent.like(f"{prefix}%"))
        .all()
    )
    result = {"matched": len(matched), "deprecated": 0, "purged": 0}

    for memory in matched:
        if not purge:
            if memory.maturity == "deprecated":
                continue
            deprecate_memory(
                session, memory,
                reason or f"Rolled back via `memee forget --source {prefix}`",
            )
            result["deprecated"] += 1
        else:
            memory_id = memory.id
            body_hash = content_hash(memory.content)
            log_event(
                session, ACTION_DELETE,
                memory_id=memory_id, before_hash=body_hash,
                actor_agent=memory.source_agent or "", commit=True,
            )
            purge_memory(session, memory)
            result["purged"] += 1

    return result
