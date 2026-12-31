"""Memory-Driven Code Review: scan git diffs against institutional memory.

Scans code changes (git diff text) against:
- Anti-patterns: flag known mistakes before merge
- Validated patterns: confirm good practices are being followed
- Decisions: check consistency with org decisions

Returns structured warnings and confirmations.
"""

from __future__ import annotations

import re

from sqlalchemy.orm import Session

from memee.engine.search import search_memories
from memee.storage.models import (
    MaturityLevel,
    Memory,
    MemoryType,
)


# Identifier token extractor shared by the diff side and the anti-pattern
# side of ``_check_anti_patterns``. Matches dotted/underscored/bare words of
# 4+ chars — deliberately broad; ``_is_code_shaped`` below is what narrows
# this down to real evidence.
_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z_0-9.]{3,}")

# A handful of single-word builtins/APIs that are unambiguously code even
# without punctuation (``eval``, not ``layout``). Deliberately small and
# domain-agnostic — general programming vocabulary, not tied to any one
# project's stack or language, so it doesn't need to grow per-project.
_CODE_VOCAB = {
    "eval", "exec", "pickle", "subprocess", "getattr", "setattr",
    "yaml", "sqlite", "postgres", "regex", "asyncio", "threading",
    "multiprocessing", "requests", "httpx", "flask", "fastapi",
    "pydantic", "pytest", "malloc", "memcpy", "strcpy", "sprintf",
}

# A generic English word never has an uppercase letter after its first
# character — a real identifier (``SceneTree``, ``SaveManager``) does.
_INNER_CAP_RE = re.compile(r"[a-z][A-Z]")


def _is_code_shaped(token: str) -> bool:
    """True when ``token`` looks like a real code identifier rather than a
    plain English word plucked out of prose.

    This is the fix for the false-positive class where an anti-pattern's
    free-text ``trigger``/``title`` happens to share an ordinary word (e.g.
    "input", "shell", "tests", "default", "layout") with an unrelated diff.
    Those words are real English and appear in almost every diff; treating
    them as "precise identifier evidence" (the old behavior) drove the
    anti-pattern false-positive rate through the roof — see
    ``warning_ineffective`` volume on triggers whose *only* evidence was a
    shared dictionary word.

    A token counts as code-shaped when it:
      * contains a ``.`` or ``_`` (dotted call / snake_case — ``root.size``,
        ``coach_seen``, ``SaveManager.save_game``), or
      * has an uppercase letter after its first character (camelCase /
        PascalCase — ``SceneTree``), or
      * contains a digit (``sha256``, ``utf8`` — rare in prose), or
      * is one of a small, domain-agnostic curated vocabulary of
        unambiguously-code builtins (``eval``, ``pickle``, …).

    A bare lowercase dictionary word never matches any of these — which is
    the point.
    """
    if not token:
        return False
    if "." in token or "_" in token:
        return True
    if any(ch.isdigit() for ch in token):
        return True
    if _INNER_CAP_RE.search(token):
        return True
    return token.lower() in _CODE_VOCAB


# File extensions: ``Shelf.kt`` / ``settings.json`` / ``install-fold.sh`` look
# dotted but name a *file*, which says where an anti-pattern lives, not what
# the diff does. They count as weak evidence only.
_FILE_EXTS = frozenset({
    "kt", "kts", "java", "json", "sh", "py", "md", "xml", "gradle", "yaml",
    "yml", "toml", "js", "ts", "tsx", "jsx", "swift", "txt", "html", "css",
    "gd", "tscn", "cfg", "ini", "plist", "lock", "rs", "go", "rb", "c", "h",
    "cpp", "sql", "csv", "log", "pro", "properties",
})

# Parenthetical examples in a trigger ("(e.g. TILEDUO homeGridHeightFit)",
# "(such as Foo.bar)") illustrate the rule; they are not its signature.
_EXAMPLE_CLAUSE_RE = re.compile(
    r"\(\s*(?:e\.g\.?|i\.e\.?|such as|for example|like)\b[^)]*\)",
    re.IGNORECASE,
)

STRONG, WEAK = 2, 1


def _evidence_strength(token: str) -> int:
    """How much a trigger token proves when it shows up in a diff.

    Returns ``STRONG`` (2), ``WEAK`` (1) or 0 (not code evidence at all).
    Judged on the token in its ORIGINAL case — lowercasing first erases the
    camelCase signal, which is how ``ShelfKind`` once went unrecognised while
    sentence fragments such as ``e.g.`` / ``phone.`` (a trailing dot made them
    look "dotted") passed as evidence.

    * strong — a qualified call/member (``SaveManager.save_game``,
      ``javaClass.simpleName``), a snake_case name (``coach_seen``) or a
      curated builtin (``eval``). Specific enough that one hit is meaningful.
    * weak — a bare camelCase/PascalCase name (``safeDrawing``, ``ShelfKind``:
      common in any diff of that codebase), a name with a digit (``base64``)
      or a file name (``Shelf.kt``). Weak hits only count in pairs.
    """
    t = token.strip(".")
    if len(t) < 4:
        return 0
    if "." in t:
        segs = t.split(".")
        # ``e.g`` / ``a..b`` are prose or noise; a member access has real
        # (>=2 char) parts on both sides.
        if any(len(seg) < 2 for seg in segs):
            return 0
        if segs[-1].lower() in _FILE_EXTS:
            return WEAK
        return STRONG
    if "_" in t:
        return STRONG
    if t.lower() in _CODE_VOCAB:
        return STRONG
    if _INNER_CAP_RE.search(t) or any(ch.isdigit() for ch in t):
        return WEAK
    return 0


# Reject diffs above this size. Bigger inputs (generated SQL dumps, vendored
# deps, blobs mistakenly included) cause the regex engine to scan MB of text
# per memory — scanning 50 MB is a soft DoS on the host process. We fail early
# with a clear error; callers should split or truncate.
MAX_DIFF_BYTES = 5_000_000


class DiffTooLargeError(ValueError):
    """Raised when the input diff exceeds ``MAX_DIFF_BYTES``."""


def review_diff(
    session: Session,
    diff_text: str,
    project_path: str = "",
    max_warnings: int = 20,
) -> dict:
    """Scan a git diff against organizational memory.

    Returns:
        warnings: anti-patterns found in the diff
        confirmations: good patterns detected
        suggestions: related patterns that might help

    Raises:
        DiffTooLargeError: diff exceeds ``MAX_DIFF_BYTES`` (5 MB).
    """
    if diff_text and len(diff_text) > MAX_DIFF_BYTES:
        raise DiffTooLargeError(
            f"diff too large to review ({len(diff_text)} bytes > "
            f"{MAX_DIFF_BYTES}); truncate or split"
        )

    # Extract meaningful tokens from diff (added lines only)
    added_lines = _extract_added_lines(diff_text)
    if not added_lines:
        return {
            "warnings": [], "confirmations": [], "suggestions": [],
            "stats": {
                "lines_scanned": 0,
                "keywords_extracted": 0,
                "warnings_count": 0,
                "confirmations_count": 0,
            },
        }

    # Build search context from diff content
    context_text = " ".join(added_lines[:50])  # Limit context size
    keywords = _extract_keywords(added_lines)

    warnings, related_aps = _check_anti_patterns(session, context_text, keywords)
    confirmations = _check_good_patterns(session, context_text, keywords)
    suggestions = _find_suggestions(session, context_text, keywords)

    # Anti-patterns that are topically related but never violatable by a
    # diff (see _check_anti_patterns) are surfaced here — related, not a
    # warning — rather than silently dropped.
    suggestions = suggestions + related_aps

    return {
        "warnings": warnings[:max_warnings],
        "confirmations": confirmations[:10],
        "suggestions": suggestions[:5],
        "stats": {
            "lines_scanned": len(added_lines),
            "keywords_extracted": len(keywords),
            "warnings_count": len(warnings),
            "confirmations_count": len(confirmations),
        },
    }


def review_file_content(
    session: Session,
    content: str,
    filename: str = "",
) -> dict:
    """Review a single file's content against institutional memory.

    Lighter than review_diff — used for scanning specific files.
    """
    keywords = _extract_keywords(content.split("\n"))
    context = " ".join(keywords)

    warnings, related_aps = _check_anti_patterns(session, context, keywords)
    suggestions = _find_suggestions(session, context, keywords) + related_aps

    return {
        "file": filename,
        "warnings": warnings[:10],
        "suggestions": suggestions[:5],
    }


def _extract_added_lines(diff_text: str) -> list[str]:
    """Extract only added lines from a unified diff.

    Skips:
      * binary-file hunks (``Binary files a/x and b/x differ``) — scanning
        binary blobs with text regexes is noise at best, crashes at worst.
      * rename-only headers (``rename from a/…`` / ``rename to b/…``) — no
        content change, should not trigger keyword detectors.
    """
    lines: list[str] = []
    skip_hunk = False
    for line in diff_text.split("\n"):
        # diff --git header resets the "skip" flag for a new hunk.
        if line.startswith("diff --git "):
            skip_hunk = False
            continue
        # Binary file marker — skip until next diff header.
        if "Binary files " in line and line.endswith("differ"):
            skip_hunk = True
            continue
        # Rename-only headers are informational; don't scan them as content.
        if line.startswith("rename from ") or line.startswith("rename to "):
            continue
        if skip_hunk:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            # Remove the leading + and strip
            content = line[1:].strip()
            if content and not content.startswith("#"):  # Skip comments
                lines.append(content)
    return lines


def _extract_keywords(lines: list[str]) -> list[str]:
    """Extract meaningful keywords from code lines.

    Tightened vs the original:
      * HTTP detector covers all common verbs (``patch``/``head``/``options``)
        and also ``session.get(...)`` / ``client.post(...)``, not only the
        bare ``requests.*`` form.
      * Secret detector requires an assignment to a QUOTED string; plain
        variable names like ``user_token_field`` no longer false-positive.
      * Env-config uses ``os.environ[...]`` as a positive form. ``os.environ``
        alone is fine API usage and should not flag.
      * Each detected keyword is deduplicated via a set (the keyword loop
        already did that; we keep one detector per logical concept).
    """
    keywords: set[str] = set()

    # Common patterns to detect
    detectors = [
        (r"\bimport\s+(\w+)", "import"),
        (r"\bfrom\s+(\w+)", "import"),
        # HTTP libs: requests, httpx, aiohttp, session/client objects.
        (
            r"\b(?:requests|httpx|aiohttp|session|client)\."
            r"(?:get|post|put|delete|patch|head|options)\b",
            "http",
        ),
        (r"\.execute\(", "database"),
        (r"\bSELECT\s+\*", "select-star"),
        (r"\beval\s*\(", "eval"),
        (r"\beval\s*\(", "security"),
        (r"\bexec\s*\(", "exec"),
        (r"\bexec\s*\(", "security"),
        (r"\btimeout\b", "timeout"),
        # os.environ["KEY"] / os.environ.get("KEY") / os.getenv("KEY")
        (
            r"\bos\.environ\s*\[[\"'][^\"']+[\"']\]"
            r"|\bos\.environ\.get\s*\("
            r"|\bos\.getenv\s*\(",
            "env-config",
        ),
        # Assigning a literal-string secret, e.g. API_KEY = "abc123". Plain
        # variable names such as `user_token_field` no longer match because
        # we require `= "…"` on the same line.
        (
            r"\b(?:password|api[_-]?key|secret[_-]?key|auth[_-]?token)"
            r"\s*=\s*[\"'][^\"']+[\"']",
            "secrets",
        ),
        (r"\basync\s+def\b|\bawait\s+", "async"),
        (r"\bthreading\b|\bThread\s*\(|\bmultiprocessing\b", "concurrency"),
        (r"\bexcept\s*:", "bare-except"),
        (r"\bexcept\s+Exception\s*:", "broad-except"),
        (r"\bgit\s+reset\s+--hard\b", "git-reset"),
        (r"\buseEffect\b|\buseState\b|\buseCallback\b", "react-hooks"),
        (r"\bcomponentDidMount\b|\bcomponentWillMount\b", "react-legacy"),
        (r"style\s*=\s*\{\{", "inline-styles"),
        (r"\.query\([^)]*\)\.all\(\)", "orm-query"),
        (r"\bfor\s+\w+\s+in\s+.*\.all\(\)", "n-plus-one"),
        (r"\bretry\b|\bbackoff\b|\btenacity\b", "retry-logic"),
        (r"\blogging\.|\blogger\.", "logging"),
        (r"\bpytest\b|\bunittest\b|\btest_\w+", "testing"),
    ]

    combined = "\n".join(lines)
    for pattern, keyword in detectors:
        if re.search(pattern, combined, re.IGNORECASE):
            keywords.add(keyword)

    # Also extract plain words that might match memory tags. Unicode-safe:
    # `\b[a-z]{4,15}\b` keeps us inside ASCII identifiers and never trips on
    # Czech/Cyrillic filenames inside diff headers.
    words = re.findall(r"\b[a-z]{4,15}\b", combined.lower())
    important_words = {
        "timeout", "retry", "cache", "index", "query", "async",
        "await", "sqlite", "postgres", "react", "flask", "fastapi",
        "pydantic", "pytest", "security", "validation", "error",
        "exception", "logging", "deploy", "docker", "migration",
    }
    keywords.update(w for w in words if w in important_words)

    return list(keywords)


def _check_anti_patterns(
    session: Session,
    context: str,
    keywords: list[str],
    limit: int = 10,
) -> tuple[list[dict], list[dict]]:
    """Retrieve anti-patterns that match the diff, scored by evidence.

    Returns ``(warnings, related)``. ``warnings`` are anti-patterns a real
    diff can actually violate; ``related`` are anti-patterns that are
    topically relevant but must never be reported as a violation (see
    "code-detectable" below) — the caller folds these into ``suggestions``.

    History:
      v1: for every anti-pattern in the DB, compare its tag set to the
          extracted keyword set and emit a warning on ANY overlap. One
          shared tag like ``python`` or ``http`` flagged every unrelated
          anti-pattern in the store — a ~90% false-positive rate in
          adversarial seeds.
      v2: hybrid-search the anti-pattern subspace, then require an
          "identifier" overlap between the diff and the trigger+title text.
          Still too loose: the identifier regex accepted any 4+ char
          lowercase word, so a trigger like "OnboardingCoach._offer... in
          a SceneTree; **tests** assumed changing only coach_seen was
          memory-only" false-positived on ANY diff that touched a test
          file, because "tests" is common English, not evidence. Worse: an
          anti-pattern whose trigger describes a *behavioral* action (e.g.
          "sending `adb shell input tap` to navigate the phone while Tom is
          using it") can never be violated by a diff at all — the violation
          is a live tool call, not a code state — yet its trigger text still
          shares ordinary words ("shell", "input") with unrelated diffs and
          kept "matching".
      v3 (current):
        1. Hybrid search the anti-pattern subspace on (context + keywords)
           so the ranker scores real content/trigger matches, not just tags.
        2. Identifier evidence is drawn from ``trigger`` only (not title —
           title is topical prose, trigger is the concrete "when this
           happens" condition) and filtered through ``_is_code_shaped``:
           a plain English word is no longer "precise" just because it is
           4+ characters. ``eval`` still matches (curated code vocabulary);
           ``shell``/``input``/``tests``/``default``/``layout`` do not.
        3. ``AntiPattern.detection`` (an explicit, structured signature the
           author can set) always wins when present — a literal/`|`- or
           `,`-separated substring match against the diff's raw text.
        4. An anti-pattern is *code-detectable* only if step 2 finds at
           least one code-shaped token in its trigger, or ``detection`` is
           set. When it is NOT code-detectable, no diff can ever violate it
           — its trigger is describing something a diff cannot see (a live
           action, an environment, a human's state) — so it is at most
           surfaced as a topically related suggestion via ``related``,
           never a warning.
      v4 (2026-10): the v3 filter had two holes, found by replaying real
          TILEDUO diffs against the live brain (122 ``warning_ineffective``
          in a month):
          * ``_is_code_shaped`` ran on the LOWERCASED token, so camelCase
            never counted, while a trailing sentence dot made prose tokens
            ("e.g.", "phone.", "branch.") look like dotted calls — those
            were the actual "evidence". Strength is now judged on the
            original-case, dot-stripped token (``_evidence_strength``).
          * One ubiquitous identifier flagged a whole codebase. Now: example
            clauses ("(e.g. Foo.bar)") and the memory's own tag names
            (project name) are not evidence; weak hits (bare camelCase,
            digits, file names) count only in pairs; a trigger naming >=3
            identifiers is a conjunction and needs 2 distinct hits.
          For anything the heuristic cannot express, set
          ``AntiPattern.detection``.
    """
    from memee.engine.search import search_memories

    query = (context or "") + " " + " ".join(keywords or [])
    query = query.strip()
    if not query:
        return [], []

    candidates = search_memories(
        session,
        query,
        tags=keywords or None,
        memory_type=MemoryType.ANTI_PATTERN.value,
        limit=limit * 3,
        use_vectors=False,  # review is a hot path; vectors add cold-start cost
        record_telemetry=False,  # diff review is not a user search — see search.py
    )

    # Extract concrete identifiers from the diff text itself (not the abstract
    # review-keyword catalog). These are precise: ``requests.get`` from the
    # diff matches ``requests.get without timeout`` from a trigger. Shared
    # *generic* tags like "http" are not enough — they flag every unrelated
    # antipattern tagged with "http" and drive the FP rate to ~90%.
    diff_tokens = {
        t.strip(".").lower() for t in _IDENTIFIER_RE.findall(context or "")
    }
    diff_text_lower = (context or "").lower()

    keyword_set = {k.lower() for k in (keywords or [])}

    warnings: list[dict] = []
    related: list[dict] = []

    # An explicit ``detection`` signature (e.g. ``MEMEE_INTERNAL_FLAG``) is
    # often a single opaque token that shares no lexical overlap with its
    # own trigger/consequence prose — BM25/tag candidate generation above
    # can miss it entirely, which would silently defeat the whole point of
    # giving an author a precise, structured escape hatch. So detection-
    # bearing anti-patterns are looked up directly, same scoping as the
    # predictive push (brain + staging + professional-realm sharing), not
    # through hybrid-search recall.
    detectable_direct_ids: set[str] = set()
    from memee.storage.brains import brain_clause
    from memee.engine.realm_filter import REALM_PROFESSIONAL, sharing_filters
    from memee.storage.staging import active_clause as _staging_active_clause
    from memee.storage.models import AntiPattern as _AntiPattern

    direct_rows = (
        session.query(Memory, _AntiPattern)
        .join(_AntiPattern, _AntiPattern.memory_id == Memory.id)
        .filter(
            Memory.type == MemoryType.ANTI_PATTERN.value,
            Memory.maturity != MaturityLevel.DEPRECATED.value,
            _AntiPattern.detection.isnot(None),
            _AntiPattern.detection != "",
            _staging_active_clause(),
            brain_clause(),
            *sharing_filters(session, realms=[REALM_PROFESSIONAL]),
        )
        .all()
    )
    for memory, ap in direct_rows:
        detection = ap.detection or ""
        detection_hits = [
            frag for frag in (f.strip() for f in re.split(r"[|,]", detection))
            if frag and frag.lower() in diff_text_lower
        ]
        if not detection_hits:
            continue
        detectable_direct_ids.add(memory.id)
        mem_tags = set(memory.tags or [])
        warnings.append({
            "type": "anti_pattern",
            "memory_id": memory.id,
            "title": memory.title,
            "severity": ap.severity or "medium",
            "trigger": ap.trigger or "",
            "consequence": ap.consequence or "",
            "alternative": ap.alternative or "",
            "confidence": memory.confidence_score,
            "matched_keywords": sorted(mem_tags & keyword_set),
            "evidence": {
                "identifier_hits": sorted(detection_hits),
                "bm25_score": 0.0,
                "tag_score": 0.0,
                "total_score": 0.0,
            },
        })

    for hit in candidates:
        memory = hit["memory"]
        if memory.maturity == MaturityLevel.DEPRECATED.value:
            continue
        if memory.id in detectable_direct_ids:
            continue  # already emitted via the direct detection lookup above
        ap = memory.anti_pattern
        trigger = (ap.trigger if ap else "") or ""
        mem_tags = set((memory.tags or []))
        tag_overlap = mem_tags & keyword_set

        # 1. Explicit structured signature (author-provided) always wins.
        # ``|`` or ``,`` separated literal fragments; any one matching the
        # diff's raw text is a hit. (Rows that matched are already handled
        # by the direct lookup above; this also catches a ``detection`` set
        # but unmatched here — bookkeeping only, doesn't fire.)
        detection = (ap.detection if ap else "") or ""
        detection_hits = [
            frag for frag in (f.strip() for f in re.split(r"[|,]", detection))
            if frag and frag.lower() in diff_text_lower
        ]

        # 2. Code-shaped identifiers drawn from TRIGGER only, so a generic
        # word in the title/consequence can never count as evidence.
        # Example clauses ("(e.g. Foo.bar)") are dropped, tokens are judged in
        # their original case (see ``_evidence_strength``), and a bare name that
        # is one of the memory's own tags (the project/subject name) is topic,
        # not a signature.
        trigger_sig = _EXAMPLE_CLAUSE_RE.sub(" ", trigger)
        tag_names = {str(t).lower() for t in mem_tags}
        ap_code_tokens: dict[str, int] = {}
        for raw in _IDENTIFIER_RE.findall(trigger_sig):
            strength = _evidence_strength(raw)
            key = raw.strip(".").lower()
            if strength == WEAK and key in tag_names:
                continue  # bare subject/project name (a tag): topic, not signature
            if strength:
                ap_code_tokens[key] = max(strength, ap_code_tokens.get(key, 0))
        identifier_hits = sorted(
            t for t in diff_tokens if t in ap_code_tokens
        )

        is_code_detectable = bool(detection) or bool(ap_code_tokens)

        if not is_code_detectable:
            # Behavioral / non-code trigger: a diff can never violate this,
            # by construction. At most a topically related suggestion.
            if tag_overlap:
                related.append({
                    "memory_id": memory.id,
                    "title": memory.title,
                    "maturity": memory.maturity,
                    "confidence": memory.confidence_score,
                    "relevance": hit.get("total_score", 0.0),
                    "reason": "behavioral trigger — not detectable from a diff",
                })
            continue

        # An explicit detection signature always suffices. Identifier
        # evidence must be corroborated: a trigger that names three or more
        # identifiers describes a *conjunction* (BoxWithConstraints.maxHeight
        # padded by WindowInsets.safeDrawing), so two distinct ones must
        # co-occur; and weak hits (bare camelCase, file names) only count in
        # pairs. Without this, one ubiquitous identifier flags every diff of
        # the codebase it belongs to.
        if not detection_hits:
            needed = 2 if len(ap_code_tokens) >= 3 else 1
            strength = sum(ap_code_tokens[h] for h in identifier_hits)
            if len(identifier_hits) < needed or strength < STRONG:
                continue
        precise_hits = sorted(set(identifier_hits) | set(detection_hits))
        if not precise_hits:
            continue

        warnings.append({
            "type": "anti_pattern",
            "memory_id": memory.id,
            "title": memory.title,
            "severity": ap.severity if ap else "medium",
            "trigger": trigger,
            "consequence": ap.consequence if ap else "",
            "alternative": ap.alternative if ap else "",
            "confidence": memory.confidence_score,
            "matched_keywords": sorted(tag_overlap),
            "evidence": {
                "identifier_hits": precise_hits,
                "bm25_score": hit.get("bm25_score", 0.0),
                "tag_score": hit.get("tag_score", 0.0),
                "total_score": hit.get("total_score", 0.0),
            },
        })

    severity_order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    warnings.sort(
        key=lambda w: (
            severity_order.get(w["severity"], 4),
            -w.get("evidence", {}).get("total_score", 0.0),
        )
    )
    return warnings[:limit], related[:limit]


def _check_good_patterns(
    session: Session,
    context: str,
    keywords: list[str],
) -> list[dict]:
    """Check if diff follows known good patterns."""
    confirmations = []
    keyword_set = set(keywords)

    # Scope like every other read: active brain, circulating rows, and the F1
    # realm/sensitivity filter (a code review draws on professional patterns —
    # a personal memory or another brain's must not leak into it). review's
    # other checks already go through search_memories; this raw query didn't.
    from memee.engine.realm_filter import sharing_filters
    from memee.storage.brains import active_brain
    from memee.storage.staging import active_memories

    q = active_brain(
        active_memories(
            session.query(Memory).filter(
                Memory.type == MemoryType.PATTERN.value,
                Memory.maturity.in_([
                    MaturityLevel.VALIDATED.value,
                    MaturityLevel.CANON.value,
                ]),
            )
        )
    )
    for _clause in sharing_filters(session):
        q = q.filter(_clause)
    good_patterns = q.all()

    for memory in good_patterns:
        mem_tags = set(memory.tags or [])
        overlap = mem_tags & keyword_set

        if overlap and len(overlap) >= 2:
            confirmations.append({
                "type": "good_pattern",
                "memory_id": memory.id,
                "title": memory.title,
                "maturity": memory.maturity,
                "confidence": memory.confidence_score,
                "matched_keywords": list(overlap),
            })

    # Strict ordering by maturity × confidence so the caller can take
    # ``[0]`` and trust it's the strongest pattern reuse, not just the
    # first row the DB returned. Canon outranks validated; among equal
    # maturities, higher confidence wins.
    _MATURITY_RANK = {
        MaturityLevel.CANON.value: 4,
        MaturityLevel.VALIDATED.value: 3,
        MaturityLevel.TESTED.value: 2,
        MaturityLevel.HYPOTHESIS.value: 1,
    }
    confirmations.sort(
        key=lambda c: (
            _MATURITY_RANK.get(c.get("maturity", ""), 0),
            c.get("confidence") or 0.0,
        ),
        reverse=True,
    )
    return confirmations


def _find_suggestions(
    session: Session,
    context: str,
    keywords: list[str],
) -> list[dict]:
    """Find relevant patterns that might help with the current changes."""
    if not keywords:
        return []

    results = search_memories(
        session,
        " ".join(keywords[:5]),
        tags=keywords,
        memory_type=MemoryType.PATTERN.value,
        limit=5,
        record_telemetry=False,  # diff review is not a user search — see search.py
    )

    return [
        {
            "memory_id": r["memory"].id,
            "title": r["memory"].title,
            "maturity": r["memory"].maturity,
            "confidence": r["memory"].confidence_score,
            "relevance": r["total_score"],
        }
        for r in results
    ]
