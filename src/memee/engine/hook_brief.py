"""The per-prompt (UserPromptSubmit) briefing as one callable.

``memee brief`` run by the UserPromptSubmit hook does, in order:

1. ``brief_trim.prompt_for_routing`` -- cap pasted blocks;
2. ``brief_terms.hook_prompt_is_silent`` -- chit-chat leaves with no output;
3. ``cli._clean_hook_prompt`` -- strip harness blocks, cap the length;
4. ``router.smart_briefing(per_prompt=True, use_vectors=not fast)``;
5. ``brief_trim.drop_repeated`` -- bullets this session already saw;
6. ``cli._to_compact`` -- trim to the per-prompt bullet cap and budget.

:func:`route_hook_prompt` runs exactly that sequence, calling the same
functions, so an evaluation (``engine.brief_eval``) measures whatever the
router does today without being edited when routing changes. It writes
nothing itself; the caller owns the session (and its read-only-ness).

``tests/test_brief_eval.py`` checks this against ``memee brief`` driven by a
real hook payload, so a step added to the CLI path and not here fails a test.
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: The budget the installed UserPromptSubmit hook passes (hooks_config).
HOOK_PROMPT_BUDGET = 200


@dataclass
class HookBrief:
    """What one per-prompt hook run would print."""

    task: str = ""            # the prompt after routing-cap + cleaning
    silent: bool = False      # the chit-chat early exit fired
    raw: str = ""             # smart_briefing's output (after drop_repeated)
    compact: str = ""         # what the hook prints
    bullets: list[dict] = field(default_factory=list)  # parse_briefing_bullets(compact)


def route_hook_prompt(
    session,
    project_path: str | None,
    prompt: str,
    *,
    budget: int = HOOK_PROMPT_BUDGET,
    fast: bool = True,
    seen: set[str] | None = None,
    pinned_prefix: str = "",
    with_footer: bool | None = None,
) -> HookBrief:
    """Route ``prompt`` the way the UserPromptSubmit hook does.

    ``project_path`` is what the hook passes as ``--project``
    (``$CLAUDE_PROJECT_DIR``); ``None``/``""`` means "no home project".
    ``seen`` is the session's already-shown set (``brief_trim.seen_refs``);
    ``None`` replays as a fresh session. ``pinned_prefix`` stands in for the
    hook's prepends (digest / update notices), which share the budget.
    """
    from pathlib import Path

    from memee.cli import _clean_hook_prompt, _to_compact
    from memee.engine import brief_trim
    from memee.engine.brief_terms import hook_prompt_is_silent
    from memee.engine.router import _count_tokens, smart_briefing
    from memee.engine.telemetry import parse_briefing_bullets

    routed = brief_trim.prompt_for_routing(prompt or "")
    if hook_prompt_is_silent(routed):
        return HookBrief(task="", silent=True)
    task = _clean_hook_prompt(routed)

    abs_path = None
    if project_path:
        try:
            abs_path = str(Path(project_path).resolve(strict=False))
        except OSError:
            abs_path = project_path

    per_prompt = bool((task or "").strip())
    raw = smart_briefing(
        session, abs_path, task=task, token_budget=budget,
        use_vectors=not fast, per_prompt=per_prompt,
    )
    seen = seen or set()
    if seen:
        raw, _dropped = brief_trim.drop_repeated(raw, seen)
    compact = _to_compact(
        raw, budget=budget, count_tokens=_count_tokens,
        pinned_prefix=pinned_prefix,
        max_bullets=brief_trim.max_bullets(per_prompt=per_prompt),
        with_footer=(not seen) if with_footer is None else with_footer,
    )
    return HookBrief(
        task=task, silent=False, raw=raw, compact=compact,
        bullets=parse_briefing_bullets(compact),
    )
