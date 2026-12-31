"""Secret redaction shared across write surfaces.

The CMAM bridge has always stripped API keys before exporting a memory to a
Claude-visible store. Plan 4.2/#8 extends the same hygiene to the *ingest*
side: the transcript miner and the context store take untrusted conversation
text, and that text is later re-exported (``memee://contexts``, CMAM sync).
Redacting at write time means a leaked key never lands in the DB, not just
that it's scrubbed on the way out.

One regex, one function, imported by ``adapters/cmam``, ``engine/context_store``
and ``engine/transcript`` so every surface redacts identically.
"""

from __future__ import annotations

import re

# High-signal credential shapes. Deliberately conservative — matching a
# structured token prefix (or a labelled assignment), not "any long base64-ish
# blob" — so we redact real keys without mangling ordinary content (hashes,
# UUIDs, base64 data). Order matters only where two alternatives could match the
# same position; the multi-line private-key block and the labelled forms come
# first so they win over the narrower token shapes.
SECRET_RE = re.compile(
    r"-----BEGIN[A-Z ]*PRIVATE KEY-----[\s\S]*?-----END[A-Z ]*PRIVATE KEY-----"  # PEM key block
    r"|(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqps?|https?)://"
    r"[^\s:@/]+:[^\s:@/]+@"                          # scheme://user:pass@ (inline creds)
    r"|(?i:bearer)\s+[A-Za-z0-9._~+/=-]{16,}"        # Authorization: Bearer <token>
    r"|(?i:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|token)"
    # labelled assignment: password=… secret: … — but the VALUE has to look
    # like a credential, not like prose. Ordinary English ("add a token:
    # parameter", "api_key: undefined", "secret: rotation procedure") used to
    # match on the 6-char floor alone and hard-blocked whole episodes. A real
    # secret carries a digit or one of _-./+= , or is long (≥20 chars).
    r"\s*[=:]\s*[\"']?(?=[^\s\"']*[0-9_./+=-]|[^\s\"']{20,})[^\s\"']{6,}"
    r"|sk-[a-zA-Z0-9-]{20,}"                         # OpenAI / Anthropic keys (incl. sk-ant-/sk-proj-)
    r"|AKIA[0-9A-Z]{16}"                             # AWS access keys
    r"|AIza[0-9A-Za-z_-]{35}"                        # Google API keys
    r"|glpat-[a-zA-Z0-9_.-]{20,}"                    # GitLab tokens
    r"|ghp_[a-zA-Z0-9]{36}"                          # GitHub classic PATs
    r"|github_pat_[A-Za-z0-9_]{22,}"                 # GitHub fine-grained PATs
    r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"  # JWT
    r"|xox[baprs]-[a-zA-Z0-9-]{10,}"                 # Slack tokens
)

REDACTED = "[REDACTED]"


def redact_secrets(text: str) -> str:
    """Replace recognised credential tokens in ``text`` with ``[REDACTED]``."""
    if not text:
        return text
    return SECRET_RE.sub(REDACTED, text)


# ── PII regex tier (F1) ──────────────────────────────────────────────────
#
# The tier-1 detector from docs/personal-memory-design.md §"Detekce citlivosti":
# always-on, cheap, structured PII. It powers two things — ``classify_sensitivity``
# (write-time routing: an email makes a memory ``confidential``, a card number
# ``secret``) and ``redact_pii`` (scrub PII above a ceiling when a memory is
# shared or its scope is promoted). The NER and LLM tiers stay pluggable stubs
# (see below) so spaCy/GLiNER and a local oMLX classifier can slot in later
# without touching the callsites.

# Sensitivity levels, ascending. Kept local so this module stays dependency-free
# (its docstring's promise); mirrors ``storage.realms.SENSITIVITY_ORDER``.
PUBLIC, INTERNAL, CONFIDENTIAL, SECRET = "public", "internal", "confidential", "secret"
_ORDER = (PUBLIC, INTERNAL, CONFIDENTIAL, SECRET)

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

# Phone: international ``+CC`` form, or a grouped national form (3-3-3 with
# separators). Requiring a ``+`` prefix or separators keeps bare digit runs
# (ids, timestamps, versions) from reading as phone numbers.
PHONE_RE = re.compile(
    r"(?:\+\d{1,3}[\s.\-]?)?(?:\(?\d{2,4}\)?[\s.\-])\d{2,4}[\s.\-]?\d{2,4}(?:[\s.\-]?\d{2,4})?"
    r"|\+\d{6,15}\b"
)

# What the two patterns above also match and is nobody's contact. A date read as
# a phone number ("2026-12-14") made every dated decision confidential, and so
# invisible to briefings.
_NOT_PHONE_RE = re.compile(
    r"\b(?:19|20)\d{2}([-./])\d{1,2}\1\d{1,2}(?:[T ]\d{1,2}:\d{2}(?::\d{2})?(?:[.+]\d[\d:]*)?)?"
    r"|\b\d{1,2}[./-]\s?\d{1,2}[./-]\s?(?:19|20)\d{2}\b"
    r"|\b\d{1,3}(?:\.\d{1,3}){3}\b"
)
_NOT_EMAIL_RE = re.compile(
    r"^(?:git|no-?reply)@|@[1-4]x\.\w+$", re.I
)
_PHONE_DIGITS = 9


def _find_phones(text: str) -> list[tuple[int, int]]:
    """Spans of phone numbers: nine digits or more (eight after a ``+``), not
    a date or an IP address, not a slice of a longer number or identifier."""
    masked = _NOT_PHONE_RE.sub(lambda m: "x" * len(m.group(0)), text)
    spans = []
    for m in PHONE_RE.finditer(masked):
        found = m.group(0)
        if sum(c.isdigit() for c in found) < _PHONE_DIGITS - found.startswith("+"):
            continue
        before, after = masked[:m.start()][-1:], masked[m.end():][:1]
        if before.isalnum() or before in ("_", "-", ".") or after.isalnum() or after == "_":
            continue
        spans.append(m.span())
    return spans


def _find_emails(text: str) -> list[tuple[int, int]]:
    return [m.span() for m in EMAIL_RE.finditer(text) if not _NOT_EMAIL_RE.search(m.group(0))]


# Czech birth number (rodné číslo) and US SSN — structured national ids.
RC_RE = re.compile(r"\b\d{6}/\d{3,4}\b")
SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")

# IBAN: country + 2 check digits + up to 30 alnum. Word-bounded.
IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")

# Candidate payment-card runs: 13-19 digits, optionally spaced/dashed in
# groups. Luhn-validated before it counts, so ordinary long numbers don't trip.
_CARD_CANDIDATE_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")


def _luhn_ok(digits: str) -> bool:
    """Luhn checksum — the last-digit check every real card number satisfies."""
    ds = [int(c) for c in digits if c.isdigit()]
    if not 13 <= len(ds) <= 19:
        return False
    total, parity = 0, len(ds) % 2
    for i, d in enumerate(ds):
        if i % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _find_cards(text: str) -> list[tuple[int, int]]:
    """Spans of Luhn-valid card numbers in ``text``."""
    spans = []
    for m in _CARD_CANDIDATE_RE.finditer(text):
        if _luhn_ok(m.group()):
            spans.append((m.start(), m.end()))
    return spans


# ── Pluggable NER / LLM tiers (stubs) ────────────────────────────────────
#
# Tier 2 (local NER — spaCy/GLiNER/Presidio) and tier 3 (local LLM classifier
# via oMLX) are declared here as no-op hooks so the write path can call them
# unconditionally. Until a detector is registered they return nothing, so the
# regex tier runs standalone with zero heavy dependencies.

_ner_detector = None  # Callable[[str], list[dict]] | None
_llm_classifier = None  # Callable[[str], str | None] | None


def register_ner_detector(fn) -> None:
    """Register a tier-2 NER detector (spaCy/GLiNER/Presidio). TODO: wire GLiNER."""
    global _ner_detector
    _ner_detector = fn


def register_llm_classifier(fn) -> None:
    """Register a tier-3 local-LLM sensitivity classifier. TODO: wire oMLX."""
    global _llm_classifier
    _llm_classifier = fn


def detect_pii_ner(text: str) -> list[dict]:
    """Tier-2 entities. No-op ``[]`` until a detector is registered."""
    if _ner_detector is None:
        return []
    try:
        return list(_ner_detector(text) or [])
    except Exception:
        return []


def classify_sensitivity_llm(text: str) -> str | None:
    """Tier-3 sensitivity guess. ``None`` until a classifier is registered."""
    if _llm_classifier is None:
        return None
    try:
        return _llm_classifier(text)
    except Exception:
        return None


def _max_level(*levels: str) -> str:
    """The most-sensitive of the given levels (unknown → INTERNAL floor)."""
    ranks = [_ORDER.index(x) for x in levels if x in _ORDER]
    return _ORDER[max(ranks)] if ranks else INTERNAL


def classify_sensitivity(text: str) -> str:
    """Infer a memory's sensitivity from structured PII (regex tier).

    ``secret`` for payment cards / national id numbers, ``confidential`` for
    email / phone / IBAN, otherwise ``internal`` (the safe floor — never
    auto-``public``; that requires an explicit choice). A registered LLM tier
    can raise the level but never lower it below the regex verdict.
    """
    if not text:
        return INTERNAL
    if RC_RE.search(text) or SSN_RE.search(text) or _find_cards(text):
        level = SECRET
    elif _find_emails(text) or _find_phones(text) or IBAN_RE.search(text):
        level = CONFIDENTIAL
    else:
        level = INTERNAL
    llm = classify_sensitivity_llm(text)
    return _max_level(level, llm) if llm else level


def was_misread(text: str) -> bool:
    """The first version of the regex tier called this confidential, today's
    does not. Lets old rows be corrected without touching a level someone set."""
    old = EMAIL_RE.search(text or "") or PHONE_RE.search(text or "")
    return bool(old) and classify_sensitivity(text) == INTERNAL


def redact_pii(text: str, level: str = INTERNAL) -> str:
    """Redact PII whose sensitivity exceeds ``level``, plus all credentials.

    Used on the sharing / scope-promotion path: a memory shared under an
    ``internal`` ceiling has its email/phone/card/id numbers scrubbed while
    its body stays intact locally. Credentials (``SECRET_RE``) are always
    redacted regardless of ``level``. ``level`` is the *ceiling* — PII at or
    below it is left in place.
    """
    if not text:
        return text
    ceiling = _ORDER.index(level) if level in _ORDER else _ORDER.index(INTERNAL)
    out = redact_secrets(text)  # credentials always go

    # secret-tier PII: cards, national ids — redacted unless ceiling is secret.
    if ceiling < _ORDER.index(SECRET):
        out = RC_RE.sub(REDACTED, out)
        out = SSN_RE.sub(REDACTED, out)
        for start, end in reversed(_find_cards(out)):
            out = out[:start] + REDACTED + out[end:]

    # confidential-tier PII: email/phone/IBAN — redacted unless ceiling is
    # confidential or higher.
    if ceiling < _ORDER.index(CONFIDENTIAL):
        out = IBAN_RE.sub(REDACTED, out)
        for find in (_find_emails, _find_phones):
            for start, end in reversed(find(out)):
                out = out[:start] + REDACTED + out[end:]
    return out
