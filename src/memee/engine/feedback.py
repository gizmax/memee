"""Post-task feedback loop: did the agent USE what Memee taught?

Measures teaching effectiveness:
  1. Was agent briefed? (pre-task)
  2. Did agent follow patterns? (during task — check diff)
  3. Did agent violate warnings? (during task — check diff)
  4. Record outcome (post-task — success/failure)

Feedback feeds back into confidence:
  - Pattern used + succeeded → validate (boost confidence)
  - Warning heeded → validate anti-pattern
  - Warning ignored + failed → stronger anti-pattern signal
  - Pattern used + failed → invalidate (maybe it's wrong)

Minting (v2.4.21, plan 2.1)
---------------------------

The loop above only ever *rated* memories that already existed. A fix
commit, however, is the clearest learning signal a repository produces:
somebody wrote code, it was wrong, and this diff is the correction. When
the commit message says so (``fix``, ``revert``, ``hotfix``, ``regression``)
and a hunk in the diff matched no memory at all, that hunk is minted as a
lesson candidate and pushed through the quality gate with ``source="llm"``.
Hunks that *did* match keep their old behaviour — they validate the memory
they matched, they are not re-learned.
"""

from __future__ import annotations

import re

from sqlalchemy.orm import Session

from memee.engine.confidence import update_confidence
from memee.engine.impact import ImpactType, record_impact
from memee.engine.review import review_diff
from memee.storage.models import (
    Memory,
    MemoryValidation,
)


# A commit message that admits something was broken. ``fix``/``fixes``/
# ``fixed``/``fixup``/``hotfix``/``bugfix``, ``revert``, ``regression``,
# ``rollback``, ``patch``. Deliberately not ``feat``/``chore`` — a feature
# commit teaches nothing about a mistake.
FIX_COMMIT_RE = re.compile(
    r"\b(?:fix(?:e[sd]|up)?|hotfix|bugfix|revert(?:ed|s)?|regression"
    r"|rollback|roll back|patch(?:ed)?|broke|broken)\b",
    re.IGNORECASE,
)

# A hunk worth minting has to say something. Two added lines of import
# reshuffling is not a lesson; the gate would reject it anyway, and
# filtering here keeps the rejection log honest about real candidates.
_MIN_HUNK_LINES = 2
_MIN_HUNK_CHARS = 40
_MAX_MINTED = 3
_MAX_HUNK_EXCERPT = 900

_HUNK_HEADER = re.compile(r"^@@ ")
_FILE_HEADER = re.compile(r"^\+\+\+ b/(.+)$")


def split_hunks(diff_text: str) -> list[dict]:
    """Split a unified diff into ``{file, added}`` hunks.

    ``added`` holds the added lines with their ``+`` stripped — the same
    view ``review.py`` scans, so "this hunk matched a memory" means the
    same thing in both places.
    """
    hunks: list[dict] = []
    current_file = ""
    current: dict | None = None

    for line in (diff_text or "").split("\n"):
        header = _FILE_HEADER.match(line)
        if header:
            current_file = header.group(1).strip()
            current = None
            continue
        if line.startswith("--- ") or line.startswith("diff --git"):
            current = None
            continue
        if _HUNK_HEADER.match(line):
            current = {"file": current_file, "added": []}
            hunks.append(current)
            continue
        if current is not None and line.startswith("+") and not line.startswith("+++"):
            current["added"].append(line[1:])

    return [h for h in hunks if h["added"]]


def unmatched_hunks(diff_text: str, matched_keywords) -> list[dict]:
    """Hunks whose added lines contain none of the matched keywords.

    ``matched_keywords`` is the union of ``matched_keywords`` across the
    warnings and confirmations ``review_diff`` produced. A hunk that
    contains one of them is already accounted for by an existing memory —
    minting it again would create a near-duplicate the gate then merges,
    which is churn, not learning.
    """
    needles = {k.lower() for k in (matched_keywords or []) if k}
    out: list[dict] = []
    for hunk in split_hunks(diff_text):
        body = "\n".join(hunk["added"])
        if len(hunk["added"]) < _MIN_HUNK_LINES or len(body.strip()) < _MIN_HUNK_CHARS:
            continue
        low = body.lower()
        if any(n in low for n in needles):
            continue
        out.append(hunk)
    return out


def mint_from_diff(
    session: Session,
    diff_text: str,
    commit_message: str,
    matched_keywords,
    *,
    project_path: str = "",
    agent: str = "",
    session_id: str = "",
) -> list[dict]:
    """Mint lesson candidates from a fix commit's unmatched hunks.

    Returns the gate verdicts (``recorded`` / ``merged`` / ``rejected`` /
    ``flagged``), one per candidate. An empty list means the commit was
    not a fix, or every hunk was already explained by a memory.
    """
    if not commit_message or not FIX_COMMIT_RE.search(commit_message):
        return []

    from memee.engine.transcript import Candidate, infer_tags, record_candidate

    subject = (commit_message.strip().split("\n", 1)[0] or "").strip()[:150]
    verdicts: list[dict] = []

    for hunk in unmatched_hunks(diff_text, matched_keywords)[:_MAX_MINTED]:
        filename = hunk["file"] or "the working tree"
        title = f"Fix in {filename}: {subject}" if subject else f"Fix in {filename}"
        body = "\n".join(hunk["added"])[:_MAX_HUNK_EXCERPT]
        content = (
            f"Commit message: {commit_message.strip()[:500]}\n\n"
            f"File: {filename}\n\n"
            f"The change that fixed it:\n{body}\n\n"
            "Mined from a fix commit whose hunk matched no existing memory. "
            "WHY this was wrong is not yet recorded — validate or correct it "
            "before trusting it."
        )
        candidate = Candidate(
            kind="memory",
            title=title[:200],
            content=content,
            heuristic="fix-commit",
            memory_type="lesson",
            tags=infer_tags(
                subject + "\n" + body, paths=[filename], project=project_path
            ),
        )
        verdicts.append(record_candidate(
            session, candidate,
            project=project_path, agent=agent, session_id=session_id,
        ))

    return verdicts


def post_task_review(
    session: Session,
    diff_text: str,
    project_path: str = "",
    agent: str = "",
    model: str = "",
    outcome: str = "success",
    commit_message: str = "",
    session_id: str = "",
) -> dict:
    """Review what happened after a task and extract learnings.

    Args:
        diff_text: git diff of changes made
        project_path: project where task was done
        agent: agent/developer name
        model: AI model used
        outcome: "success" or "failure"
        commit_message: the commit this diff belongs to, when there is
            one. A fix/revert message unlocks minting (see module
            docstring); anything else leaves the old behaviour exactly
            as it was.
        session_id: the harness's session id, when the caller knows it —
            the Stop hook reads it off stdin. It scopes implicit outcome
            learning to *this* conversation's briefings; without it the
            time window is the only matcher and another chat's briefing
            can be credited with this task's success.

    Returns:
        Teaching effectiveness report
    """
    # Scan diff against memory
    review = review_diff(session, diff_text, project_path)

    warnings_violated = review["warnings"]
    good_patterns_followed = review["confirmations"]
    stats = review.get("stats", {})

    project = None
    if project_path:
        from pathlib import Path
        abs_path = str(Path(project_path).resolve())
        from memee.storage.projects import project_at

        project = project_at(session, abs_path)

    project_id = project.id if project else None

    # Record impact for each pattern followed
    patterns_recorded = 0
    for pattern in good_patterns_followed:
        mem = session.get(Memory, pattern.get("memory_id"))
        if mem:
            record_impact(
                session, mem.id,
                ImpactType.KNOWLEDGE_REUSED.value,
                agent=agent, model=model, project_id=project_id,
                trigger="Post-task review detected pattern usage",
                memory_shown=mem.title,
                agent_action="Applied pattern in code",
                outcome=outcome,
            )

            # Validate: pattern was used
            if outcome == "success":
                v = MemoryValidation(
                    memory_id=mem.id, project_id=project_id,
                    validated=True, validator_model=model,
                    evidence=f"Auto-detected in diff. Task outcome: {outcome}",
                )
                session.add(v)
                update_confidence(mem, True, project_id, model)

            patterns_recorded += 1

    # Record impact for each warning violated
    violations_recorded = 0
    for warning in warnings_violated:
        mem_id = warning.get("memory_id")
        if mem_id:
            mem = session.get(Memory, mem_id)
            if not mem:
                continue

            # A violation means the agent wrote code that matches a known
            # anti-pattern. We map outcome to one of three honest states:
            #   - failure → MISTAKE_MADE     (warning ignored, real damage)
            #   - success → WARNING_INEFFECTIVE (warning ignored, got lucky)
            # We deliberately do NOT credit MISTAKE_AVOIDED here — that
            # would be a metric that lies about what happened, and bad
            # numbers ruin the trust users have to put in this dashboard
            # for it to be worth running.
            if outcome == "success":
                impact_kind = ImpactType.WARNING_INEFFECTIVE.value
                outcome_text = (
                    "Warning ignored; task succeeded anyway. The warning "
                    "did not change the agent's behaviour."
                )
            else:
                impact_kind = ImpactType.MISTAKE_MADE.value
                outcome_text = (
                    f"Warning ignored. Task outcome: {outcome}"
                )
            record_impact(
                session, mem.id,
                impact_kind,
                agent=agent, model=model, project_id=project_id,
                trigger="Post-task review detected anti-pattern violation",
                memory_shown=mem.title,
                agent_action=f"Violated warning: {warning.get('title', '')}",
                outcome=outcome_text,
                severity_avoided=warning.get("severity", "medium"),
            )

            # If task FAILED and warning was violated → strong signal
            if outcome == "failure":
                v = MemoryValidation(
                    memory_id=mem.id, project_id=project_id,
                    validated=True, validator_model=model,
                    evidence="Warning ignored → task failed. Strong validation.",
                )
                session.add(v)
                update_confidence(mem, True, project_id, model)

            violations_recorded += 1

    session.commit()

    # ── Minting: what nothing in the store could explain ──
    #
    # Runs after the commit above so a gate rejection (the common case)
    # can never roll back the impact/validation work that already
    # succeeded. Failures here are swallowed: learning something new is
    # a bonus, and it must not cost the review that already ran.
    minted: list[dict] = []
    from memee.config import get_settings

    if commit_message and get_settings().mint_fix_commits:
        matched_keywords: list[str] = []
        for item in list(warnings_violated) + list(good_patterns_followed):
            matched_keywords.extend(item.get("matched_keywords") or [])
        try:
            minted = mint_from_diff(
                session, diff_text, commit_message, matched_keywords,
                project_path=project_path, agent=agent,
            )
        except Exception:
            minted = []
    minted_ok = [m for m in minted if m.get("status") in ("recorded", "merged")]

    # ── Implicit validation from the outcome (engine/outcome.py) ──
    #
    # The diff review above can only rate memories whose *keywords appear in
    # the diff*. Everything else the briefing showed — the reasoning that
    # stopped the agent from writing the wrong thing in the first place —
    # left no trace, which is why real brains sat at 33 memories, all
    # hypothesis. So: if this task went well, the task-routed memories the
    # briefing showed are marked as *applied* — once per session, capped,
    # audited. Applied, not validated: implicit credit moves
    # application_count and can lift hypothesis → tested, and it touches
    # neither confidence nor the Beta posterior the canon gate reads.
    #
    # Success here is deliberately narrow: no anti-pattern violation, plus a
    # positive signal that work actually landed. Memories already rated by
    # the diff match are excluded — they were just validated above, and
    # counting the same evidence twice is the inflation bug this feature
    # must not reintroduce.
    outcome_learning: dict = {"learned": 0, "reason": "skipped"}
    try:
        from memee.engine.outcome import learn_from_outcome
        from memee.provenance import current_session

        rated_ids = {
            item.get("memory_id")
            for item in list(warnings_violated) + list(good_patterns_followed)
            if item.get("memory_id")
        }
        # Contrary outcome: a fix/revert commit after a briefing is weak
        # negative evidence for the shown memories that cover the same area.
        # Separate, capped channel (engine/behavioral.py); best-effort.
        if commit_message:
            from memee.engine.behavioral import record_fix_commit_contra

            record_fix_commit_contra(
                session,
                session_id=(session_id or "").strip() or current_session() or None,
                project_path=project_path,
                commit_message=commit_message,
                diff_text=diff_text,
                model_name=model or None,
            )
        outcome_learning = learn_from_outcome(
            session,
            session_id=(session_id or "").strip() or current_session() or None,
            success=(outcome == "success" and not warnings_violated),
            project_path=project_path,
            commit_landed=bool(commit_message),
            commit_message=commit_message,
            patterns_followed=patterns_recorded,
            exclude_memory_ids=rated_ids,
            model_name=model or None,
        )
    except Exception:
        outcome_learning = {"learned": 0, "reason": "error"}

    # Teaching effectiveness
    total_taught = len(good_patterns_followed) + len(warnings_violated)
    effectiveness = (
        patterns_recorded / max(total_taught, 1)
        if total_taught > 0 else None
    )

    # ── Pick the single most-significant memory for the Stop receipt ──
    #
    # The Stop hook surfaces *one* sentence — the highest-impact thing that
    # happened. Significance order, highest first:
    #
    #   1. MISTAKE_MADE         (warning ignored AND task failed)
    #   2. WARNING_INEFFECTIVE  (warning ignored, task succeeded — got lucky)
    #   3. patterns_followed    (agent applied a known canon)
    #   4. new_patterns         (Memee learned something — currently 0)
    #
    # We map the chosen memory back to a row + ImpactType string so the
    # caller can render it without re-querying.
    most_sig_id: str | None = None
    most_sig_title: str | None = None
    most_sig_kind: str | None = None
    most_sig_maturity: str | None = None

    if warnings_violated:
        # Highest-severity violation wins. ``warnings`` from review.py is
        # already severity-sorted (critical → low), so element 0 is fine.
        top = warnings_violated[0]
        most_sig_id = top.get("memory_id") or None
        most_sig_title = top.get("title") or None
        most_sig_kind = (
            ImpactType.MISTAKE_MADE.value
            if outcome == "failure"
            else ImpactType.WARNING_INEFFECTIVE.value
        )
        most_sig_maturity = top.get("maturity") or None
    elif good_patterns_followed:
        # No violations — surface the strongest pattern reuse. v2.1.1
        # added a strict maturity × confidence sort in review.py so
        # ``[0]`` is the canon-est, most-confident reuse — not just the
        # first DB row.
        top = good_patterns_followed[0]
        most_sig_id = top.get("memory_id") or None
        most_sig_title = top.get("title") or None
        most_sig_kind = ImpactType.KNOWLEDGE_REUSED.value
        most_sig_maturity = top.get("maturity") or None
    elif minted_ok:
        # Nothing was reused and nothing was violated, but the fix commit
        # taught us something new. Lowest rung of the significance order —
        # a freshly minted hypothesis is the weakest claim Memee makes.
        top = minted_ok[0]
        most_sig_id = top.get("memory_id") or None
        most_sig_title = top.get("title") or None
        most_sig_kind = "new_pattern"
        most_sig_maturity = "hypothesis"

    return {
        "patterns_followed": len(good_patterns_followed),
        "warnings_violated": len(warnings_violated),
        "new_patterns": len(minted_ok),
        "minted": minted,
        "outcome_learning": outcome_learning,
        "implicitly_validated": outcome_learning.get("learned", 0),
        "patterns_details": [
            {"title": p.get("title", ""), "maturity": p.get("maturity", "")}
            for p in good_patterns_followed
        ],
        "violations_details": [
            {"title": w.get("title", ""), "severity": w.get("severity", "")}
            for w in warnings_violated
        ],
        "most_significant_memory_id": most_sig_id,
        "most_significant_memory_title": most_sig_title,
        "most_significant_kind": most_sig_kind,
        "most_significant_memory_maturity": most_sig_maturity,
        "outcome": outcome,
        "teaching_effectiveness": round(effectiveness, 2) if effectiveness is not None else None,
        "keywords_scanned": stats.get("keywords_extracted", 0),
        "lines_scanned": stats.get("lines_scanned", 0),
    }
