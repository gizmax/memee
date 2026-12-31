"""Edition detection — Memee (personal) vs Memee Pro (companies).

F4 of the product spec (§3). Memee ships in two editions:

  * ``personal`` — the OSS single-user product. All three realms usable, the
    personal realm is the core, sharing is opt-in. This is the default.
  * ``pro`` — the company edition, built on the licence-gated ``memee-team``
    package (User/Team/scoping/SSO/audit). Its defining privacy stance: the
    **personal realm is OFF org-wide by default** — a firm does not (and for
    GDPR/liability reasons must not) hold employees' personal data. Even when
    an admin turns the personal realm back on it stays strictly private to the
    employee: never team/org scope, never propagated, the admin never sees it.

This module only *detects* the edition and supplies the default
``Brain.policy`` for each. Enforcement of the personal-realm switch lives in
:func:`memee.plugins.check_write_allowed` (write path) and in ``memee_team``
scoping (promotion path); the realm predicates themselves live in
``memee.storage.realms``. Nothing here writes to the database.
"""

from __future__ import annotations

import os

PERSONAL = "personal"
PRO = "pro"


def current_edition(session=None) -> str:
    """Return the active edition, ``"personal"`` or ``"pro"``.

    Resolution order (first match wins):

    1. **Env override** — ``MEMEE_EDITION`` is authoritative in *both*
       directions. ``MEMEE_EDITION=pro`` forces Pro (even without the
       ``memee-team`` package installed — a degraded Pro where the policy
       switches work but scoping/SSO/audit do not); any other value forces
       personal. This lets an operator pin the edition explicitly and lets
       tests exercise Pro without a licence.
    2. **memee-team plugin** — if the licence-gated package has registered its
       multi-user hooks (:func:`memee.plugins.is_multi_user_active`), the
       install is a company deployment → Pro.
    3. **Brain policy** — when a ``session`` is supplied and the active brain's
       policy carries ``{"edition": "pro"}`` (written by Pro onboarding via
       :func:`edition_defaults`), the brain is Pro.
    4. Otherwise → personal (the OSS default; no behaviour change).

    Never raises: a policy read failure degrades to personal.
    """
    env = os.environ.get("MEMEE_EDITION")
    if env:
        return PRO if env.strip().lower() == PRO else PERSONAL

    # memee-team registers a non-default visible_memories hook on import.
    from memee import plugins
    if plugins.is_multi_user_active():
        return PRO

    if session is not None:
        try:
            from memee.storage.realms import current_brain_policy
            policy = current_brain_policy(session)
            if str(policy.get("edition", "")).lower() == PRO:
                return PRO
        except Exception:
            pass

    return PERSONAL


def edition_defaults(edition: str) -> dict:
    """Return the default ``Brain.policy`` for ``edition``.

    * **personal** — every realm allowed, personal sharing OFF (the user opts
      in per :func:`memee.storage.realms.default_policy`). The personal realm
      is the core of the product.
    * **pro** — allowed realms are ``professional`` + ``project`` only
      (**personal OFF** — the company default; an admin may add ``personal``
      back to ``allowed_realms`` but it stays private to the employee),
      personal sharing OFF, and team/org promotion ON.

    The returned dict is meant to be stored on ``Brain.policy``; it carries an
    ``"edition"`` marker so :func:`current_edition` can read the edition back
    from a brain even without the ``memee-team`` package present.
    """
    from memee.storage.realms import Realm, Sensitivity, default_policy

    if str(edition).lower() == PRO:
        return {
            "edition": PRO,
            # Personal realm intentionally absent → disabled org-wide.
            "allowed_realms": [Realm.PROFESSIONAL.value, Realm.PROJECT.value],
            "sharing": {
                Realm.PROFESSIONAL.value: True,
                Realm.PROJECT.value: True,
                # Even if an admin re-enables the personal realm, it is never
                # shared beyond its owner.
                Realm.PERSONAL.value: False,
            },
            "share_sensitivity_ceiling": Sensitivity.INTERNAL.value,
            # Team/org promotion is a Pro capability (enforced by memee-team).
            "promotion": {"team": True, "org": True},
        }

    # Personal edition: the safe single-user default plus an edition marker.
    policy = default_policy()
    policy["edition"] = PERSONAL
    return policy
