"""Realm + sensitivity enforcement seam (product-spec F1).

The privacy model has three *realms* — ``professional`` (work knowledge,
today's canon), ``personal`` (facts/preferences about the user), ``project``
(current per-project work) — and an orthogonal *sensitivity* axis
(``public`` < ``internal`` < ``confidential`` < ``secret``). This module is
the single place the read / briefing / propagation / delivery surfaces reach
for the predicate that enforces "share professional + project freely, keep
personal and above-ceiling sensitivity home unless the brain policy opts in".

Why a seam and not inline filters
---------------------------------

Same rationale as ``storage.staging`` / ``storage.brains``: half of Memee's
hot reads are raw SQL, so the filter has to exist in two dialects, and having
exactly one greppable helper per surface is what keeps the enforcement
auditable when the next read surface is added. ``grep -rn realm_filter src/``
is the exhaustive list of where the F1 privacy axis is enforced.

Ownership + graceful degradation
--------------------------------

The primitive clauses (``realm_clause``, ``realm_sql``,
``sensitivity_ceiling_clause``) and the policy helpers (``current_brain_policy``,
``realm_allowed``, ``sharing_allowed``) live in ``memee.storage.realms`` and
are owned there. This module *imports and composes* them; it never
re-implements them. If ``storage.realms`` has not been merged yet
(``REALMS_AVAILABLE`` is False) every helper degrades to an identity no-op so
the pre-F1 behaviour — every memory professional/internal, everything shared —
is preserved bit-for-bit and the existing suite stays green. Enforcement
switches on automatically the moment ``storage.realms`` lands.

Backward compatibility
----------------------

``Memory.realm`` server-defaults to ``professional`` and
``Memory.sensitivity`` to ``internal``, so every legacy / un-classified row
matches the default read set (professional + project) and the default
sensitivity ceiling (internal). The filter only ever *subtracts* newly
classified ``personal`` / ``confidential`` / ``secret`` rows — a fresh install
sees no change.
"""

from __future__ import annotations

try:
    from memee.storage.realms import (  # type: ignore
        Realm,
        Sensitivity,
        current_brain_policy,
        realm_allowed,
        realm_clause,
        realm_sql,
        sensitivity_ceiling_clause,
        sharing_allowed,
    )

    REALMS_AVAILABLE = True
except Exception:  # storage.realms not merged yet — degrade to identity no-ops
    REALMS_AVAILABLE = False

    Realm = None  # type: ignore
    Sensitivity = None  # type: ignore

    def current_brain_policy(session):  # type: ignore
        return {}

    def realm_allowed(policy, realm) -> bool:  # type: ignore
        return True

    def sharing_allowed(policy, realm, scope) -> bool:  # type: ignore
        # Pre-F1: personal-sharing OFF is the documented default, but with no
        # realm column classified everything is professional, so nothing is
        # subtracted regardless of what this returns.
        return False

    def realm_clause(realms=None):  # type: ignore
        from sqlalchemy import true

        return true()

    def realm_sql(alias, realms):  # type: ignore
        return ("1=1", {})

    def sensitivity_ceiling_clause(max_level):  # type: ignore
        from sqlalchemy import true

        return true()


__all__ = [
    "REALMS_AVAILABLE",
    "Realm",
    "Sensitivity",
    "current_brain_policy",
    "realm_allowed",
    "realm_clause",
    "realm_sql",
    "sensitivity_ceiling_clause",
    "sharing_allowed",
    # Composed helpers (this module's own API):
    "REALM_PROFESSIONAL",
    "REALM_PERSONAL",
    "REALM_PROJECT",
    "SENSITIVITY_INTERNAL",
    "read_realms",
    "sharing_filters",
    "sharing_sql",
    "memory_shareable",
]

# Canonical realm / sensitivity string values. Prefer the enum's own value so
# a rename in ``storage.realms`` propagates here; fall back to the documented
# literals in degraded mode.
REALM_PROFESSIONAL = getattr(getattr(Realm, "PROFESSIONAL", None), "value", "professional")
REALM_PERSONAL = getattr(getattr(Realm, "PERSONAL", None), "value", "personal")
REALM_PROJECT = getattr(getattr(Realm, "PROJECT", None), "value", "project")

SENSITIVITY_INTERNAL = getattr(getattr(Sensitivity, "INTERNAL", None), "value", "internal")

# Sensitivity order low→high. Used only by the object-level ``memory_shareable``
# gate (row-at-a-time paths that can't run ``sensitivity_ceiling_clause``);
# query paths use the owned clause. Matches the F1 spec ladder.
_SENSITIVITY_ORDER = ["public", "internal", "confidential", "secret"]

# The realms an agent may read/receive on a cross-agent surface by default:
# professional (institutional canon) + project (ephemeral per-project work).
# Personal is added only when the brain policy opts in.
_BASE_SHARED_REALMS = (REALM_PROFESSIONAL, REALM_PROJECT)


def read_realms(
    policy,
    *,
    include_personal: bool = False,
    scope: str = "all-agents",
    base: tuple[str, ...] | None = None,
) -> list[str]:
    """Resolve the realm value-list an agent may read on a shared surface.

    ``base`` defaults to professional + project. Personal is appended only
    when ``include_personal`` is set (explicit caller request) or the brain
    ``policy`` permits sharing personal at ``scope``.
    """
    realms = list(base if base is not None else _BASE_SHARED_REALMS)
    if include_personal or sharing_allowed(policy, REALM_PERSONAL, scope):
        if REALM_PERSONAL not in realms:
            realms.append(REALM_PERSONAL)
    return realms


def sharing_filters(
    session,
    *,
    include_personal: bool = False,
    max_sensitivity: str | None = SENSITIVITY_INTERNAL,
    scope: str = "all-agents",
    realms: list[str] | None = None,
    policy=None,
) -> list:
    """ORM ``AND``-able clauses enforcing the F1 privacy axis for a shared read.

    Returns ``[]`` (a no-op) in degraded mode, so the caller's query is
    unchanged when ``storage.realms`` is absent.

    * ``realms`` — explicit realm allow-list; when None it is resolved from
      the policy (professional + project, plus personal when permitted).
    * ``max_sensitivity`` — sensitivity ceiling; ``None`` disables the ceiling
      (owner-facing search sees its own confidential rows), a level name caps
      sharing at that level (delivery / cross-agent default: ``internal``).
    """
    if not REALMS_AVAILABLE:
        return []
    if policy is None:
        policy = current_brain_policy(session)
    allow = (
        realms
        if realms is not None
        else read_realms(policy, include_personal=include_personal, scope=scope)
    )
    clauses = [realm_clause(allow)]
    if max_sensitivity is not None:
        clauses.append(sensitivity_ceiling_clause(max_sensitivity))
    return clauses


def sharing_sql(
    session,
    alias: str = "m",
    *,
    include_personal: bool = False,
    scope: str = "all-agents",
    realms: list[str] | None = None,
    policy=None,
) -> tuple[str, dict]:
    """Raw-SQL ``AND``-able realm predicate + params for the ``memories`` table.

    Mirrors ``storage.brains.brain_sql``. Returns ``("1=1", {})`` in degraded
    mode. Sensitivity is intentionally not folded in here — the only raw-SQL
    caller (the router's canon FTS probe) needs the realm gate; sensitivity on
    that surface is enforced by the ORM hydration that follows.
    """
    if not REALMS_AVAILABLE:
        return ("1=1", {})
    if policy is None:
        policy = current_brain_policy(session)
    allow = (
        realms
        if realms is not None
        else read_realms(policy, include_personal=include_personal, scope=scope)
    )
    return realm_sql(alias, allow)


def _sensitivity_rank(level: str | None) -> int:
    if not level:
        return _SENSITIVITY_ORDER.index("internal")
    try:
        return _SENSITIVITY_ORDER.index(level)
    except ValueError:
        # Unknown label — treat as the safe (highest) level so it is withheld.
        return len(_SENSITIVITY_ORDER)


def memory_shareable(
    memory,
    *,
    include_personal: bool = False,
    max_sensitivity: str | None = SENSITIVITY_INTERNAL,
    scope: str = "all-agents",
    policy=None,
) -> bool:
    """Row-at-a-time equivalent of :func:`sharing_filters`.

    For delivery gates (``cmam.is_eligible_for_cmam``) that decide per object
    rather than per query. Returns ``True`` in degraded mode.
    """
    if not REALMS_AVAILABLE:
        return True
    realm = getattr(memory, "realm", None) or REALM_PROFESSIONAL
    if realm == REALM_PERSONAL and not include_personal:
        if policy is None or not sharing_allowed(policy, REALM_PERSONAL, scope):
            return False
    if max_sensitivity is not None:
        sens = getattr(memory, "sensitivity", None) or SENSITIVITY_INTERNAL
        if _sensitivity_rank(sens) > _sensitivity_rank(max_sensitivity):
            return False
    return True
