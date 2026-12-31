"""Extension points for another package.

Sharing with a team does not use them (see :mod:`memee.team`). In particular,
``visible_memories`` filters search only, not every way to read a memory:
it is not an access control and must not carry one.

Available hooks:
    - `current_user_id` — returns an opaque user identifier or None
    - `visible_memories` — filter a Memory query to what the user may see
    - `promote` — move a memory between scopes (team/org)
    - `can_promote` — boolean guard for whether promotion is allowed
    - `on_record` — post-record hook (audit log, notification, etc.)

Adding a hook:
    ``` memee.plugins.register("promote", my_promote_fn) ```

Reading a hook (OSS callsites):
    ``` memee.plugins.get("promote") ```  # returns the registered impl or default
"""

from __future__ import annotations

from typing import Any, Callable

_HOOKS: dict[str, Callable[..., Any]] = {}


def register(hook_name: str, impl: Callable[..., Any]) -> None:
    """Register or replace a hook implementation."""
    _HOOKS[hook_name] = impl


def get(hook_name: str) -> Callable[..., Any] | None:
    """Return the registered implementation or None."""
    return _HOOKS.get(hook_name)


def call(hook_name: str, *args, default=None, **kwargs):
    """Call a hook; return `default` if not registered."""
    fn = _HOOKS.get(hook_name)
    if fn is None:
        return default() if callable(default) else default
    return fn(*args, **kwargs)


# ── Single-user defaults ──


def _default_current_user_id(*args, **kwargs) -> str | None:
    """OSS: no identity concept. Returns None regardless of args so that
    callers can pass a session, a request, or nothing — whichever is handy.
    """
    return None


def _default_visible_memories(session, base_query=None, user_id=None):
    """OSS: a user sees every memory they recorded locally.

    ``base_query`` is optional for backward compatibility. When callers pass
    a pre-built query (with other filters already applied) we return it as
    the visibility-applied query so the engine can keep composing without
    materialising ids up front.
    """
    from memee.storage.models import Memory
    return base_query if base_query is not None else session.query(Memory)


def is_multi_user_active() -> bool:
    """True iff the `memee-team` package (or another integrator) has
    registered a non-default ``visible_memories`` hook.

    Used by OSS engine modules to decide whether to apply scoping by default
    (when the hook is registered we MUST apply it on every Memory query —
    bypassing it is a tenancy leak). In single-user OSS this returns False
    and every query stays unfiltered, so there is no behaviour change.
    """
    fn = _HOOKS.get("visible_memories")
    return fn is not None and fn is not _default_visible_memories


def apply_visibility(session, base_query, user_id=None):
    """Apply the registered ``visible_memories`` hook to ``base_query``.

    This is the single entry point every engine path should go through before
    returning Memory rows. If no multi-user hook is registered, returns the
    query unchanged — zero cost in OSS.

    Contract: a registered hook MUST compose with the supplied ``base_query``
    (i.e. the result must be a subset of base_query). Hooks that build a
    fresh, unrelated query throw away every filter the engine already
    applied — candidate set, memory_type, maturity — and silently leak
    unrelated rows past the search ranker. We enforce this by intersecting
    the hook's output with ``base_query`` after the call. The intersection
    is cheap (an extra ``id IN (subquery)`` clause SQLite optimises into a
    semi-join) and is the most permissive enforcement strategy: bad hooks
    don't crash, but they can't widen the candidate set either.
    """
    if not is_multi_user_active():
        return base_query
    fn = _HOOKS["visible_memories"]
    try:
        result = fn(session, base_query=base_query, user_id=user_id)
    except TypeError:
        # Back-compat: older hooks only accept (session, base_query)
        try:
            result = fn(session, base_query=base_query)
        except TypeError:
            # Even older: (session) → returns a Memory query we then intersect.
            result = fn(session)

    if result is None:
        # Hook explicitly opted out of any filtering; honour base_query.
        return base_query

    # Intersect hook output with base_query to enforce composition. If the
    # hook already nested base_query the intersection is a no-op (SQLite
    # collapses ``id IN (SELECT id FROM x WHERE id IN (...))`` cleanly).
    from memee.storage.models import Memory
    return base_query.filter(
        Memory.id.in_(result.with_entities(Memory.id))
    )


class LicenseRequiredError(Exception):
    """Raised when an operation requires a feature only memee-team provides."""


def _default_promote(session, memory_id: str, target_scope: str, user_id=None):
    """OSS: promotion across scopes is a team-tier feature."""
    raise LicenseRequiredError(
        "To share a note with your team, use: memee team share <id>"
    )


def _default_can_promote(memory, target_scope: str, user=None) -> bool:
    """OSS: no promotion available."""
    return False


def classify_memory(memory) -> None:
    """Set ``realm`` / ``sensitivity`` on a fresh Memory from its content (F1).

    Write-time routing: infer the realm (professional / personal / project) and
    the sensitivity (public → secret) from the memory's title + content, but
    **never overwrite a value the caller set explicitly**. SQLAlchemy column
    defaults apply at flush, so before flush an unset ``realm``/``sensitivity``
    is ``None`` — that is exactly the "caller did not choose" signal.

    Kept as a standalone function (not only inside ``_default_on_record``) so
    an integrator that overrides ``on_record`` for its own audit trail can call
    it explicitly and keep classification working.
    """
    from memee.redaction import classify_sensitivity
    from memee.storage.realms import classify_realm

    text = f"{getattr(memory, 'title', '') or ''}\n{getattr(memory, 'content', '') or ''}"
    if getattr(memory, "realm", None) is None:
        memory.realm = classify_realm(text)
    if getattr(memory, "sensitivity", None) is None:
        memory.sensitivity = classify_sensitivity(text)


def check_write_allowed(memory, session=None) -> tuple[bool, str | None]:
    """Gate a write against the active brain's realm policy (F4).

    Returns ``(True, None)`` when the memory may be stored, or
    ``(False, reason)`` when its realm is disabled by the brain policy — the
    Memee Pro case where an admin has turned the personal realm OFF org-wide
    (``allowed_realms`` without ``"personal"``). The write path should abort
    with ``reason`` when this returns False.

    Call this *after* ``plugins.call("on_record", memory)`` so classification
    has already set ``memory.realm``. It is deliberately fail-open: if the
    realm is still unclassified, or no ``session`` is available to read the
    policy, or the read fails, the write is allowed — so the OSS single-user
    product (personal edition, every realm allowed) sees no behaviour change
    and a policy hiccup never blocks a legitimate write.

    ``session`` is required to read the per-brain policy; when omitted the
    check is a no-op. The registered ``on_record`` hook does not carry a
    session, so this is a separate function the write path calls explicitly.
    """
    realm = getattr(memory, "realm", None)
    if realm is None or session is None:
        return True, None
    try:
        from memee.storage.realms import current_brain_policy, realm_allowed
        policy = current_brain_policy(session)
    except Exception:
        return True, None
    realm_value = str(getattr(realm, "value", realm))
    # The effective policy is the brain's policy AND the active edition's
    # defaults: MEMEE_EDITION=pro disables the personal realm org-wide even
    # when no explicit pro policy was written to the brain row yet.
    edition_ok = True
    try:
        from memee.edition import current_edition, edition_defaults
        edition_allowed = edition_defaults(current_edition(session))["allowed_realms"]
        edition_ok = realm_value in edition_allowed
    except Exception:
        edition_ok = True
    if realm_allowed(policy, realm_value) and edition_ok:
        return True, None
    return False, (
        f"The {realm_value} realm is disabled by your organization's policy. "
        "This memory was not recorded. Ask an administrator to enable the "
        f"{realm_value} realm on this brain if it should be stored."
    )


def _default_on_record(memory) -> None:
    """OSS default: classify realm + sensitivity at write time (F1).

    memee-team overrides this for its audit trail; when it does it should call
    ``memee.plugins.classify_memory(memory)`` so classification still runs.
    """
    classify_memory(memory)
    return None


# Register defaults at module load.
register("current_user_id", _default_current_user_id)
register("visible_memories", _default_visible_memories)
register("promote", _default_promote)
register("can_promote", _default_can_promote)
register("on_record", _default_on_record)
