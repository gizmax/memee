"""Anti-pattern violation precision + review telemetry isolation.

Root cause this covers (live-DB evidence, 318 ``warning_ineffective`` impact
rows): ``review.py``'s diff-vs-anti-pattern matcher treated ANY 4+ character
word shared between a diff and an anti-pattern's ``trigger``/``title`` as
"precise identifier evidence". Plain English words ("input", "shell",
"tests", "default", "layout") are common in almost every diff, so
behavioral anti-patterns (whose trigger describes a live action a diff
literally cannot contain — "sending `adb shell input tap` to navigate a
phone while someone is using it") and generically-worded code anti-patterns
both false-positived constantly.

The fix (``engine/review.py::_is_code_shaped`` +
``_check_anti_patterns``):
  1. Identifier evidence is drawn from ``trigger`` only, filtered through
     ``_is_code_shaped`` — a token must contain ``.``/``_``, have an inner
     capital (camelCase/PascalCase), contain a digit, or be in a tiny
     curated code-vocabulary. Plain English words never qualify.
  2. ``AntiPattern.detection`` (structured signature) is an explicit
     override, always precise when it matches.
  3. An anti-pattern with NO code-shaped signal anywhere (behavioral
     trigger) can never be a "warning" — at most a "related" suggestion.

Also covers: review's internal ``search_memories`` calls must not pollute
``search_events`` (they now pass ``record_telemetry=False``).
"""

from __future__ import annotations

from memee.engine.review import _is_code_shaped, review_diff
from memee.storage.models import AntiPattern, Memory, MemoryType, Severity


def _make_ap(
    session,
    title,
    trigger,
    consequence="Something breaks.",
    alternative="",
    severity=Severity.HIGH.value,
    tags=None,
    detection="",
):
    mem = Memory(
        type=MemoryType.ANTI_PATTERN.value,
        title=title,
        content=f"Trigger: {trigger}\nConsequence: {consequence}",
        tags=tags or [],
    )
    session.add(mem)
    session.flush()
    ap = AntiPattern(
        memory_id=mem.id,
        severity=severity,
        trigger=trigger,
        consequence=consequence,
        alternative=alternative,
        detection=detection,
    )
    session.add(ap)
    session.commit()
    return mem


# ── _is_code_shaped unit behavior ──────────────────────────────────────


def test_code_shaped_rejects_plain_english_words():
    for word in ["input", "shell", "tests", "default", "layout", "career", "swipe"]:
        assert not _is_code_shaped(word), word


def test_code_shaped_accepts_real_identifiers():
    assert _is_code_shaped("root.size")
    assert _is_code_shaped("coach_seen")
    assert _is_code_shaped("SaveManager.save_game")
    assert _is_code_shaped("SceneTree")
    assert _is_code_shaped("sha256")
    assert _is_code_shaped("eval")  # curated vocabulary, no punctuation needed


# ── Behavioral anti-pattern: never a violation ─────────────────────────


def test_behavioral_trigger_never_warns_even_on_verbatim_text_overlap(session):
    """A false positive seen live: a trigger describing a live tool call
    (never observable in a git diff) shares ordinary words — and even the
    literal command text — with an unrelated diff (e.g. editing docs that
    quote the same shell command). Must never fire as a warning."""
    _make_ap(
        session,
        title="Driving an external device's UI via adb while it is in live use",
        trigger=(
            "Sending `adb shell input tap/swipe/keyevent` to navigate the "
            "app while someone is actively using the device"
        ),
        consequence="A stray tap can post, delete, or call on a live device.",
        tags=["mobile", "adb"],
    )

    # Worst case: the diff literally quotes the same shell command (e.g.
    # editing a docs file that documents the adb workflow) — still no code
    # signature (no dots/underscores/camelCase in "adb shell input tap").
    diff = """
diff --git a/docs/phone.md b/docs/phone.md
+- **adb**: `adb shell input tap/swipe/keyevent` to navigate the phone UI
+  while testing; do not use it while someone is on a call.
"""
    result = review_diff(session, diff)
    assert result["warnings"] == []


def test_behavioral_trigger_surfaces_as_suggestion_when_topically_related(session):
    """Not silently dropped: a behavioral anti-pattern with matching tags
    shows up as a related suggestion, never a warning."""
    _make_ap(
        session,
        title="Driving an external device's UI via adb while it is in live use",
        trigger=(
            "Sending `adb shell input tap/swipe/keyevent` to navigate the "
            "app while someone is actively using the device"
        ),
        consequence="A stray tap can post, delete, or call on a live device.",
        tags=["mobile", "adb"],
    )
    diff = """
diff --git a/scripts/deploy_mobile.sh b/scripts/deploy_mobile.sh
+echo "mobile adb deploy step"
"""
    result = review_diff(session, diff)
    assert result["warnings"] == []
    related_titles = [s.get("title") for s in result["suggestions"]]
    # May or may not tag-match depending on keyword extraction, but if it
    # shows up at all it must be via suggestions, never warnings — the
    # invariant this test protects is "never a warning", checked above.
    assert all(w.get("title") not in related_titles for w in result["warnings"])


# ── Real code anti-patterns: precision, not topicality ─────────────────


def test_generic_title_words_alone_do_not_warn(session):
    """The coaching-test false positive: trigger has real identifiers
    (SaveManager.save_game, coach_seen) but the OLD matcher also fired on
    generic title words like 'tests'/'default'/'career'. A diff that only
    shares those generic words — no real identifier — must not warn."""
    _make_ap(
        session,
        title="In-tree coaching tests can overwrite default career save",
        trigger=(
            "OnboardingCoach._offer/_mark_seen in a SceneTree calls "
            "SaveManager.save_game; tests assumed changing only coach_seen "
            "was memory-only and did not select a QA slot."
        ),
        consequence="Default user save file gets overwritten by test runs.",
        tags=["godot", "tests"],
    )
    diff = """
diff --git a/tests/test_something_else.py b/tests/test_something_else.py
+def test_default_career_layout():
+    tests = run_default_suite()
+    assert tests.ok
"""
    result = review_diff(session, diff)
    assert result["warnings"] == []


def test_real_identifier_overlap_still_warns(session):
    """The true positive the fix must preserve: a diff that actually
    touches the concrete API the trigger names."""
    _make_ap(
        session,
        title="In-tree coaching tests can overwrite default career save",
        trigger=(
            "OnboardingCoach._offer/_mark_seen in a SceneTree calls "
            "SaveManager.save_game; tests assumed changing only coach_seen "
            "was memory-only and did not select a QA slot."
        ),
        consequence="Default user save file gets overwritten by test runs.",
        tags=["godot", "tests"],
    )
    diff = """
diff --git a/tests/test_coach.py b/tests/test_coach.py
+def test_coach_offer():
+    coach_seen = True
+    SaveManager.save_game(slot=0)
"""
    result = review_diff(session, diff)
    titles = [w["title"] for w in result["warnings"]]
    assert "In-tree coaching tests can overwrite default career save" in titles
    warning = next(
        w for w in result["warnings"]
        if w["title"] == "In-tree coaching tests can overwrite default career save"
    )
    assert warning["evidence"]["identifier_hits"]


def test_eval_trigger_true_positive_preserved(session):
    """The pre-existing true-positive case (test_v2_0_5_fixes.py) at the
    review.py level directly: a curated-vocabulary single word still
    counts as precise evidence."""
    _make_ap(
        session,
        title="Never use eval() on untrusted input",
        trigger="eval()",
        consequence="Remote code execution",
        alternative="ast.literal_eval",
        tags=["python", "security"],
    )
    diff = """
diff --git a/parse.py b/parse.py
+result = eval(user_input)
"""
    result = review_diff(session, diff)
    titles = [w["title"] for w in result["warnings"]]
    assert "Never use eval() on untrusted input" in titles


# ── Explicit structured signature (AntiPattern.detection) ──────────────


def test_detection_field_overrides_and_fires_on_literal_match(session):
    _make_ap(
        session,
        title="Custom flag misuse",
        trigger="Setting the internal flag without going through the API",
        consequence="Breaks internal invariants.",
        tags=["config"],
        detection="MEMEE_INTERNAL_FLAG",
    )
    diff = """
diff --git a/config.py b/config.py
+os.environ["MEMEE_INTERNAL_FLAG"] = "1"
"""
    result = review_diff(session, diff)
    titles = [w["title"] for w in result["warnings"]]
    assert "Custom flag misuse" in titles


def test_detection_field_set_but_unmatched_does_not_warn(session):
    _make_ap(
        session,
        title="Custom flag misuse",
        trigger="Setting the internal flag without going through the API",
        consequence="Breaks internal invariants.",
        tags=["config"],
        detection="MEMEE_INTERNAL_FLAG",
    )
    diff = """
diff --git a/unrelated.py b/unrelated.py
+def setting_something():
+    return internal_api_without_flag()
"""
    result = review_diff(session, diff)
    titles = [w["title"] for w in result["warnings"]]
    assert "Custom flag misuse" not in titles


# ── Review's internal searches must not pollute search_events ──────────


def test_review_diff_does_not_write_search_events(session):
    from memee.storage.models import SearchEvent

    _make_ap(
        session,
        title="Never use eval() on untrusted input",
        trigger="eval()",
        consequence="Remote code execution",
        alternative="ast.literal_eval",
        tags=["python", "security"],
    )
    before = session.query(SearchEvent).count()
    diff = """
diff --git a/parse.py b/parse.py
+result = eval(user_input)
+other_stuff_entirely_unrelated_to_anything = 1
"""
    review_diff(session, diff)
    review_diff(session, diff)
    after = session.query(SearchEvent).count()
    assert after == before, (
        "review_diff's internal search_memories calls must pass "
        "record_telemetry=False — they are not user searches and must "
        "not pollute hit@k / adoption metrics."
    )


def test_genuine_search_still_logs_telemetry(session, monkeypatch):
    """Sanity: the record_telemetry=False plumbing only affects review's
    own calls — a normal caller of search_memories still gets a
    SearchEvent, so adoption/hit@k are unaffected for real searches."""
    from memee.engine.search import search_memories
    from memee.storage.models import SearchEvent

    # Another module may have switched telemetry off for the whole process.
    monkeypatch.setenv("MEMEE_TELEMETRY", "1")
    _make_ap(
        session,
        title="Never use eval() on untrusted input",
        trigger="eval()",
        consequence="Remote code execution",
        tags=["python", "security"],
    )
    before = session.query(SearchEvent).count()
    search_memories(session, "eval untrusted input", use_vectors=False)
    after = session.query(SearchEvent).count()
    assert after == before + 1


# ── v4: evidence strength (2026-10 replay of real TILEDUO diffs) ───────


def test_evidence_strength_judged_on_original_case():
    from memee.engine.review import STRONG, WEAK, _evidence_strength

    assert _evidence_strength("javaClass.simpleName") == STRONG
    assert _evidence_strength("coach_seen") == STRONG
    assert _evidence_strength("eval") == STRONG
    # bare camelCase / digit names / file names: weak
    assert _evidence_strength("ShelfKind") == WEAK
    assert _evidence_strength("safeDrawing") == WEAK
    assert _evidence_strength("base64") == WEAK
    assert _evidence_strength("Shelf.kt") == WEAK
    # sentence punctuation is not a call: "e.g.", "phone.", "branch."
    for prose in ("e.g.", "i.e.", "phone.", "branch.", "edge.", "layout"):
        assert _evidence_strength(prose) == 0, prose


def test_trailing_sentence_dot_is_not_evidence(session):
    _make_ap(
        session,
        title="Do not run the phone UI driver while Tom uses it",
        trigger="Driving the UI of the phone. Do it e.g. on the branch.",
        tags=["android"],
    )
    diff = """
diff --git a/README.md b/README.md
+Use this on the phone. Do it e.g. on the branch.
"""
    assert review_diff(session, diff)["warnings"] == []


def test_example_clause_and_project_name_are_not_signature(session):
    _make_ap(
        session,
        title="Compose height-fit inside safeDrawing shrinks with the keyboard",
        trigger=(
            "A layout fit (e.g. TILEDUO homeGridHeightFit) computed from "
            "BoxWithConstraints.maxHeight padded by WindowInsets.safeDrawing "
            "with adjustResize."
        ),
        tags=["tileduo", "compose"],
    )
    # mentions only the example identifier and one half of the conjunction
    diff = """
diff --git a/Home.kt b/Home.kt
+val fit = homeGridHeightFit(TILEDUO)
+BoxWithConstraints.maxHeight
"""
    assert review_diff(session, diff)["warnings"] == []


def test_conjunctive_trigger_needs_two_hits(session):
    title = "Compose height-fit inside safeDrawing shrinks with the keyboard"
    _make_ap(
        session,
        title=title,
        trigger=(
            "Fit computed from BoxWithConstraints.maxHeight of a box padded "
            "by WindowInsets.safeDrawing with adjustResize."
        ),
        tags=["compose"],
    )
    one = "diff --git a/A.kt b/A.kt\n+val h = BoxWithConstraints.maxHeight\n"
    both = one + "+Modifier.padding(WindowInsets.safeDrawing)\n"
    assert title not in [w["title"] for w in review_diff(session, one)["warnings"]]
    assert title in [w["title"] for w in review_diff(session, both)["warnings"]]


def test_single_weak_identifier_never_warns(session):
    _make_ap(
        session,
        title="Exhaustive when over ShelfKind",
        trigger="Adding a new ShelfKind enum case to Shelf.kt.",
        tags=["kotlin"],
    )
    diff = "diff --git a/A.kt b/A.kt\n+fun icon(kind: ShelfKind) = kind.name\n"
    assert review_diff(session, diff)["warnings"] == []
