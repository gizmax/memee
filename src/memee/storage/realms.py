"""Realms — the one place that knows what ``realm`` and ``sensitivity`` mean.

F1 of the product spec. A *realm* is the user-facing facade over the privacy
model: every memory belongs to exactly one of three realms —

  * ``professional`` — work knowledge (today's canon: patterns/decisions/lessons)
  * ``personal``     — facts and preferences about the user
  * ``project``      — current, per-project work (ephemeral)

Inside a realm the *sensitivity* axis (``public`` < ``internal`` <
``confidential`` < ``secret``) governs redaction and the sharing ceiling, and a
*hard blocklist* (ID documents, criminal/immigration status, API keys) is never
stored at all — not even after an opt-in.

This module mirrors ``storage.brains`` / ``storage.staging``: an explicit,
greppable predicate for each read surface (``realm_clause`` for ORM,
``realm_sql`` for raw SQL) rather than a global filter, plus the per-brain
policy accessor that says which realms an agent may see and whether the
personal realm may be shared.

Enforcement of these predicates on the read/propagation/delivery paths is
wired by the *enforcement* half (search / router / propagation / cmam / packs).
This module only defines the vocabulary, the predicates, the policy, and the
write-time classifier used by ``plugins.on_record``.
"""

from __future__ import annotations

import re
from enum import Enum

from sqlalchemy import or_

from memee.storage.models import (
    DEFAULT_BRAIN_ID,
    Brain,
    Memory,
    current_brain_id,
)

__all__ = [
    "Realm",
    "Sensitivity",
    "ALL_REALMS",
    "SENSITIVITY_ORDER",
    "realm_clause",
    "realm_sql",
    "sensitivity_ceiling_clause",
    "sensitivity_rank",
    "sensitivities_up_to",
    "default_policy",
    "current_brain_policy",
    "realm_allowed",
    "sharing_allowed",
    "is_hard_blocked",
    "classify_realm",
]


class Realm(str, Enum):
    """The three realms of memory. String-valued so ``Realm.PERSONAL == 'personal'``."""

    PROFESSIONAL = "professional"
    PERSONAL = "personal"
    PROJECT = "project"


class Sensitivity(str, Enum):
    """Sensitivity axis, ordered ``PUBLIC`` < ``INTERNAL`` < ``CONFIDENTIAL`` < ``SECRET``."""

    PUBLIC = "public"
    INTERNAL = "internal"
    CONFIDENTIAL = "confidential"
    SECRET = "secret"


#: Every realm value, as plain strings.
ALL_REALMS: tuple[str, ...] = tuple(r.value for r in Realm)

#: Ascending order — index is the rank, low = least sensitive. Used for the
#: "sensitivity ≤ ceiling" comparison (there is no numeric column to compare).
SENSITIVITY_ORDER: tuple[str, ...] = (
    Sensitivity.PUBLIC.value,
    Sensitivity.INTERNAL.value,
    Sensitivity.CONFIDENTIAL.value,
    Sensitivity.SECRET.value,
)

# Default realm for a NULL/unknown value — matches the column server_default.
_DEFAULT_REALM = Realm.PROFESSIONAL.value
_DEFAULT_SENSITIVITY = Sensitivity.INTERNAL.value


# ── Sensitivity helpers ──────────────────────────────────────────────────


def sensitivity_rank(level: str | None) -> int:
    """Ordinal rank of a sensitivity level; unknown/NULL → INTERNAL's rank."""
    try:
        return SENSITIVITY_ORDER.index((level or _DEFAULT_SENSITIVITY).lower())
    except ValueError:
        return SENSITIVITY_ORDER.index(_DEFAULT_SENSITIVITY)


def sensitivities_up_to(max_level: str) -> tuple[str, ...]:
    """Every sensitivity value ``≤ max_level`` (inclusive), least → most."""
    return SENSITIVITY_ORDER[: sensitivity_rank(max_level) + 1]


# ── Realm predicates (mirror storage.brains) ─────────────────────────────


def _normalise_realms(realms) -> tuple[str, ...]:
    """Coerce a realm / iterable-of-realms / None into a tuple of strings.

    ``None`` means "every realm" (no restriction). ``Realm`` members and raw
    strings both accepted.
    """
    if realms is None:
        return ALL_REALMS
    if isinstance(realms, (str, Realm)):
        realms = [realms]
    out = tuple(str(getattr(r, "value", r)) for r in realms)
    return out or ALL_REALMS


def realm_clause(realms=None):
    """SQLAlchemy boolean expression: this memory is in one of ``realms``.

    ``realms`` defaults to every realm (no restriction). A NULL ``realm``
    (legacy row inserted before the column existed) is treated as
    ``professional`` — the same fail-into-the-default direction ``brains``
    uses, so pre-F1 rows stay visible to work agents.
    """
    allowed = _normalise_realms(realms)
    clause = Memory.realm.in_(allowed)
    if _DEFAULT_REALM in allowed:
        return or_(clause, Memory.realm.is_(None))
    return clause


def realm_sql(alias: str = "m", realms=None) -> tuple[str, dict]:
    """Raw-SQL ``AND``-able predicate + bind params for the ``memories`` table.

    Returns ``(sql_fragment, params)``. For a set including ``professional`` the
    fragment also admits NULL (legacy rows). ``alias`` is the table alias used
    in the surrounding statement.
    """
    allowed = _normalise_realms(realms)
    keys = [f"realm_{i}" for i in range(len(allowed))]
    params = {k: v for k, v in zip(keys, allowed)}
    placeholders = ", ".join(f":{k}" for k in keys)
    frag = f"{alias}.realm IN ({placeholders})"
    if _DEFAULT_REALM in allowed:
        frag = f"({frag} OR {alias}.realm IS NULL)"
    return frag, params


def sensitivity_ceiling_clause(max_level: str):
    """SQLAlchemy boolean expression: this memory's sensitivity ``≤ max_level``.

    Comparison is by rank, not lexical (``confidential`` < ``secret`` but sorts
    after it alphabetically). A NULL sensitivity is treated as ``internal``.
    """
    allowed = sensitivities_up_to(max_level)
    clause = Memory.sensitivity.in_(allowed)
    if _DEFAULT_SENSITIVITY in allowed:
        return or_(clause, Memory.sensitivity.is_(None))
    return clause


# ── Per-brain policy ─────────────────────────────────────────────────────


def default_policy() -> dict:
    """The safe default brain policy.

    "Collect locally generously, share conservatively": every realm is
    *allowed* (all three usable on this machine), but sharing the personal
    realm beyond the owner is OFF — the personal realm is private until the
    user consciously opts in (spec §2, personal-memory-design switch (a)).
    """
    return {
        "allowed_realms": list(ALL_REALMS),
        # Which realms may leave the owner's own agents. Personal is OFF.
        "sharing": {
            Realm.PROFESSIONAL.value: True,
            Realm.PROJECT.value: True,
            Realm.PERSONAL.value: False,
        },
        # Ceiling on what may cross the sharing boundary (non-owner scopes).
        # confidential/secret stay personal until switch (a) is enabled.
        "share_sensitivity_ceiling": Sensitivity.INTERNAL.value,
    }


def _merge_policy(stored) -> dict:
    """Overlay a stored (possibly partial / NULL) policy on the defaults."""
    base = default_policy()
    if not stored or not isinstance(stored, dict):
        return base
    merged = dict(base)
    for k, v in stored.items():
        if k == "sharing" and isinstance(v, dict):
            sharing = dict(base["sharing"])
            sharing.update(v)
            merged["sharing"] = sharing
        else:
            merged[k] = v
    return merged


def current_brain_policy(session, brain_id: str | None = None) -> dict:
    """Return the effective policy for a brain, defaults filled in.

    ``brain_id`` defaults to the active brain (``MEMEE_BRAIN``). A missing
    brain row or a NULL ``policy`` column yields :func:`default_policy` — so a
    brain created before the column existed behaves as the safe default.
    Never raises: policy reads must not break a write.
    """
    bid = brain_id or current_brain_id() or DEFAULT_BRAIN_ID
    try:
        brain = session.get(Brain, bid)
        stored = getattr(brain, "policy", None) if brain is not None else None
    except Exception:
        stored = None
    return _merge_policy(stored)


def realm_allowed(policy: dict, realm: str) -> bool:
    """True iff ``realm`` is usable under ``policy`` (default: all allowed)."""
    allowed = (policy or {}).get("allowed_realms") or list(ALL_REALMS)
    return str(getattr(realm, "value", realm)) in allowed


def sharing_allowed(policy: dict, realm: str, scope: str = "all") -> bool:
    """True iff a memory in ``realm`` may be shared beyond the owner.

    ``scope`` is the target share scope (``personal`` / ``project`` /
    ``all`` / ``team`` …). Sharing to ``personal`` scope is always fine (it
    never leaves the owner); any wider scope consults the per-realm sharing
    switch. Personal realm defaults OFF.
    """
    r = str(getattr(realm, "value", realm))
    if scope == "personal":
        return True
    sharing = (policy or {}).get("sharing") or default_policy()["sharing"]
    return bool(sharing.get(r, True))


# ── Hard blocklist ───────────────────────────────────────────────────────
#
# Content that must NEVER be stored, even after a sensitivity opt-in: identity
# documents, criminal/immigration status, and API credentials. Kept
# deliberately narrow (multi-word phrases and structured tokens, not bare
# keywords) so ordinary engineering content — "Passport.js", "the project" —
# is never rejected.

# Czech birth number (rodné číslo): 6 digits / 3-4 digits.
_RC_RE = re.compile(r"\b\d{6}/\d{3,4}\b")
# US SSN: 3-2-4.
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")

_HARD_PHRASE_RE = re.compile(
    r"(?:"
    r"passport\s*(?:number|no\.?|#)"          # passport number / no
    r"|social\s+security\s+number"
    r"|driver'?s?\s+licen[cs]e\s+(?:number|no\.?)"
    r"|national\s+id(?:entity)?\s+(?:number|card\s+number)"
    r"|criminal\s+(?:record|conviction|history)"
    r"|immigration\s+status"
    # Czech
    r"|číslo\s+(?:pasu|občansk\w*\s+průkazu|op\b)"
    r"|cestovní\s+pas\s+č"
    r"|rodné\s+číslo"
    r"|trestní\s+(?:rejstřík\w*|stíhán\w*|oznámen\w*)"
    r"|imigrační\s+status"
    r"|azylov\w*\s+řízen\w*"
    r")",
    re.IGNORECASE,
)


def is_hard_blocked(text: str) -> bool:
    """True iff ``text`` contains hard-blocklisted content (never store).

    Covers identity documents, criminal/immigration status, national ID /
    birth numbers, and API credentials (via the shared ``SECRET_RE``). Errs
    toward *narrow* matches so legitimate engineering content is never
    rejected.
    """
    if not text:
        return False
    # Local import: redaction imports nothing from here, but keep the coupling
    # one-directional and lazy so a partial install can't cause an import cycle.
    from memee.redaction import SECRET_RE

    return bool(
        SECRET_RE.search(text)
        or _RC_RE.search(text)
        or _SSN_RE.search(text)
        or _HARD_PHRASE_RE.search(text)
    )


# ── Write-time realm classification ──────────────────────────────────────
#
# Conservative heuristic: default to ``professional`` (the pre-F1 behaviour),
# only move to ``personal`` on unambiguous personal-life markers, or to
# ``project`` on current-work markers. Precedence personal > project >
# professional: personal is the most-protected realm, so when a memory looks
# personal we err toward the safer classification. Markers are intentionally
# specific to avoid pulling ordinary work notes ("this project", "I like DI")
# into personal/project. The NER / LLM tiers (redaction stubs) will later
# handle the implicit cases this regex layer cannot.

# Personal-life markers. Multilingual on purpose — Memee protects the personal
# realm for any user, not only English/Czech speakers, so a German or Spanish
# user's family/home facts are classified personal (and kept out of shared
# briefings) too. High-signal markers only (spouse, kids, parents, family, home,
# birthday, address) to avoid pulling ordinary work notes into personal.
_PERSONAL_RE = re.compile(
    r"(?:"
    # English
    r"\bi\s+live\s+in\b|\bi\s+was\s+born\b|\bmy\s+(?:wife|husband|family|"
    r"son|daughter|kids?|children|home\s+address|address|birthday|"
    r"phone\s+number|partner|girlfriend|boyfriend|mother|father|parents|"
    # casual family + pets + home — a recurring 'mom'/'dog' name was being
    # frequency-detected as a work project and filed professional.
    r"mom|mum|mommy|mummy|dad|daddy|grandma|grandpa|grandmother|grandfather|"
    r"sister|brother|aunt|uncle|cousin|niece|nephew|dog|cat|pet|puppy|kitten|"
    r"house|apartment|flat|neighbou?rhood)\b"
    r"|\b(?:family\s+(?:dinner|gathering|reunion|home|visit)|birthday\s+party|"
    r"the\s+vet|veterinarian)\b"
    # Leisure / life events (a holiday is personal, not work). Kept specific —
    # "business trip" is professional, so no bare "trip"/"travel".
    r"|\b(?:holiday|vacation|honeymoon|wedding|anniversary)\b"
    r"|\b(?:on|going on|going)\s+holiday\b"
    # Leisure across languages (Urlaub/vacances/vacaciones/vacanza).
    r"|\burlaub\w*\b|\bvacances\b|\bvacacion\w*\b|\bvacanz\w*\b|\bferien\b"
    # Czech
    r"|\bdovolen\w*\b|\bsvatb\w*\b|\bvýlet\w*\b|\bprázdnin\w*\b"
    r"|\bbydl\w*\b|\bnarodil\w*\b|\bnarozen\w*\b"
    r"|\b(?:moje|můj|má|mého|mojí)\s+(?:žen\w*|manžel\w*|rodin\w*|dcer\w*|"
    r"syn(?:a|ovi|em|e|ové|ů|ům|y|ech)?|adres\w*|narozenin\w*|telefon\w*|partner\w*|matk\w*|otec|rodič\w*|"
    r"mamk\w*|mám\w*|táta|tát\w*|ségr\w*|brácha|pes|psa|kočk\w*|kocour\w*|"
    r"přítelkyn\w*|přítel|byt\w*|dům|dom\w*)\b"
    r"|\bmám\s+rád\w*\b|\bmám(?:a|ě|u|ou|y|in\w*)\b|\btát(?:a|y|ovi|ou|u)\b"
    r"|\bk\s+veterinář\w*\b"
    r"|\brodinn\w*\s+(?:oslav\w*|večeř\w*|setkání|sešlost\w*|dovolen\w*)\b"
    # German
    r"|\bich\s+wohne\s+in\b|\bgeboren\b|\bgeburtstag\b"
    r"|\bmein(?:e|er)?\s+(?:frau|mann|familie|tochter|sohn|kinder|eltern|"
    r"mutter|vater|adresse|partner\w*|freundin|freund)\b"
    # French
    r"|\bj'?habite\b|\bmon\s+anniversaire\b|\bmon\s+adresse\b"
    r"|\bm(?:a|es|on)\s+(?:femme|mari|famille|fille|fils|enfants|parents|"
    r"mère|père|copine|copain)\b"
    # Spanish
    r"|\bvivo\s+en\b|\bcumpleaños\b|\bmi\s+dirección\b"
    r"|\bmi(?:s)?\s+(?:esposa|esposo|marido|mujer|familia|hija|hijo|hijos|"
    r"padres|madre|padre|novia|novio)\b"
    # Italian
    r"|\bvivo\s+a\b|\bcompleanno\b"
    r"|\b(?:mia|mio|miei|mie)\s+(?:moglie|marito|famiglia|figlia|figlio|"
    r"figli|genitori|madre|padre)\b"
    # Polish
    r"|\bmieszkam\s+w\b|\burodziny\b"
    r"|\bm(?:oja|ój|oje|oi)\s+(?:żona|mąż|rodzina|córka|syn|dzieci|"
    r"rodzice|matka|ojciec)\b"
    r")",
    re.IGNORECASE,
)

_PROJECT_RE = re.compile(
    r"(?:"
    r"\bworking\s+on\b|\bcurrently\s+building\b|\bthis\s+sprint\b"
    r"|\bthe\s+campaign\b|\bfor\s+(?:the\s+)?client\b|\bdeadline\b"
    r"|\bcurrent\s+task\b|\bmilestone\b|\bwe'?re\s+building\b"
    # Czech current-work markers
    r"|\bkampa\w*\b|\bklient\w*\b|\bdeadlin\w*|\bmilník\w*"
    r"|\b(?:aktuálně|právě)\s+děl\w*\b|\btermín\s+odevzdán\w*"
    r"|\bpracuj\w*\s+na\s+projekt\w*"
    r")",
    re.IGNORECASE,
)


def _fold_diacritics(text: str) -> str:
    """Strip diacritics so Czech typed without háčky still matches.

    Czech users frequently type ``mam rad`` for ``mám rád``. We fold both the
    input text and (once, at import) the pattern source, then match the folded
    pattern against the folded text — so accented and unaccented Czech
    classify the same. Regex metacharacters are ASCII, so folding the pattern
    source is safe.
    """
    import unicodedata

    return "".join(
        c for c in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(c)
    )


# ASCII-folded twins of the Czech-aware patterns (built once), matched against
# folded input so diacritic-free Czech ("mam rad") classifies like "mám rád".
# Without diacritics two everyday Czech phrases read as family and home:
# "máme" (we have) as "mámě" (to mom), "má být" (should be) as "má byt".
_PERSONAL_RE_ASCII = re.compile(
    r"(?!\bmame\b|\bma\s+byt\b)(?:" + _fold_diacritics(_PERSONAL_RE.pattern) + ")",
    re.IGNORECASE,
)
_PROJECT_RE_ASCII = re.compile(_fold_diacritics(_PROJECT_RE.pattern), re.IGNORECASE)


_TIME_OFF_RE = re.compile(
    r"\b(?:holidays?|vacation|anniversary|urlaub\w*|vacances|vacacion\w*|vacanz\w*|ferien"
    r"|dovolen\w*|prazdnin\w*)\b", re.IGNORECASE)


def without_time_off(text: str) -> str:
    """The text without words for time off. A company has rules about holidays
    too, so in a note someone chose to share they are no sign of private life."""
    return _TIME_OFF_RE.sub(" ", _fold_diacritics(text))


def classify_realm(text: str) -> str:
    """Infer a memory's realm from its text. Conservative: default professional.

    Returns one of ``Realm`` values. Personal-life markers win over
    current-work markers, which win over the professional default. Matched
    diacritic-insensitively so Czech without háčky classifies the same.
    """
    if not text:
        return _DEFAULT_REALM
    folded = _fold_diacritics(text)
    if _PERSONAL_RE.search(text) or _PERSONAL_RE_ASCII.search(folded):
        return Realm.PERSONAL.value
    if _PROJECT_RE.search(text) or _PROJECT_RE_ASCII.search(folded):
        return Realm.PROJECT.value
    return _DEFAULT_REALM
