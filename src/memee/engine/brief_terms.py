"""Prompt vocabulary for the per-prompt briefing gate. Stdlib only.

The UserPromptSubmit hook runs ``memee brief`` on every prompt, and most
prompts ("ok díky", "stav?", "pokračuj") carry no topic at all. Deciding
that needs nothing but a tokenizer and two closed word lists, so they live
here, away from SQLAlchemy and pydantic-settings: ``cli.brief`` asks
:func:`hook_prompt_is_silent` *before* it imports the storage layer, and a
chit-chat prompt exits in a fraction of the time a full brief takes
(see the "Per-prompt gate" section of CLAUDE.md for the numbers).

``engine.router`` re-exports every name here, so the router, the gate and
this early exit share one definition of "noise".

Env knobs (all per-prompt path only):

  MEMEE_BRIEF_PROMPT_CHARS      chars of the prompt the gate and the search
                                see (default 600; 0 = no cap)
  MEMEE_BRIEF_PROMPT_MAX_TERMS  informative terms kept, in order of first
                                appearance (default 16; 0 = no cap)
  MEMEE_BRIEF_PROMPT_MIN_TERMS  informative terms a prompt needs before
                                Layer 1 runs (default 2)
  MEMEE_BRIEF_MIN_SCORE         the older floor shared with explicit briefs
                                (default 1); the per-prompt floor is the max
  MEMEE_BRIEF_PROMPT_GATE       0 disables the gate (and the early exit)
"""

from __future__ import annotations

import os
import re

# Task words too generic to carry relevance. Deliberately small: the point
# is to drop connectives and verbs that appear in every prompt, not to
# curate a domain vocabulary (Memee has to work for a lawyer as well as an
# engineer, so anything domain-specific stays in).
CONSCIENCE_STOPWORDS = {
    "the", "and", "for", "with", "this", "that", "from", "into", "have",
    "has", "was", "are", "you", "your", "our", "its", "not", "but", "all",
    "any", "can", "use", "using", "add", "new", "old", "one", "two", "get",
    "set", "let", "how", "why", "what", "when", "who", "where", "some",
    "more", "most", "than", "then", "them", "they", "were", "will", "would",
    "should", "could", "about", "also", "just", "like", "make", "made",
    "need", "want", "please", "code", "file", "files", "now", "here",
    "per", "via", "out", "off", "over", "under", "after", "before",
    # Common 3+ letter function words of other languages seen in prompts
    # (prepositions/conjunctions/pronouns). Without these, "pro" or "při"
    # counted as a topic term and BM25-matched any memory written in that
    # language (2026-11-15: "… pro cizí projekty" routed a whisper warning).
    # Czech / Slovak
    "pro", "při", "pri", "bez", "aby", "ale", "nebo", "ani", "než", "nez",
    "kde", "kdy", "jak", "proč", "proc", "který", "která", "které", "ktery",
    "ktera", "ktere", "tak", "taky", "také", "take", "jen", "už", "uz",
    "ještě", "jeste", "pak", "tam", "tady", "ten", "ta", "to", "toto",
    "tento", "tato", "tyto", "jsem", "jsi", "jsou", "být", "byt", "bude",
    "mám", "mam", "má", "máš", "mas", "mít", "mit", "jeho", "její", "jeji",
    "jejich", "mezi", "přes", "pres", "podle", "nad", "pod", "před", "pred",
    "kvůli", "kvuli", "jako", "jsme", "jste", "něco", "neco", "všechno",
    "vsechno", "proto", "protože", "protoze", "pokud", "když", "kdyz",
    # German / Spanish / French (short, closed set)
    "und", "der", "die", "das", "mit", "für", "fur", "von", "ist", "nicht",
    "los", "las", "del", "con", "por", "para", "una", "que", "les", "des",
    "avec", "pour", "dans", "sur", "une", "est", "pas",
}

# Pure acknowledgement / continuation utterances — "co dál?", "ok", "thanks",
# "pokračuj" — that carry no task signal in *any* language, as opposed to
# ``CONSCIENCE_STOPWORDS`` above which drops one language's connectives.
# Deliberately NOT a stopword list for Czech or English grammar (Memee must
# stay language/domain-agnostic — a lawyer's or a doctor's prompts must not
# be second-guessed by an English-tuned filter); this is the small, closed
# set of chit-chat words a per-prompt hook actually sees in this brain's two
# observed languages. Additive: a language not covered here simply isn't
# filtered yet, never mis-flagged as noise.
CHITCHAT_FILLERS = {
    # English
    "ok", "okay", "kk", "yes", "yeah", "yep", "yup", "no", "nope", "sure",
    "thanks", "thank", "thankyou", "cheers", "cool", "great", "nice",
    "good", "fine", "continue", "next", "go", "proceed", "please", "hi",
    "hello", "hey", "bye", "sup", "wow", "alright", "right",
    # Czech
    "ano", "jo", "jop", "jasne", "jasně", "ne", "nene", "diky", "díky",
    "dik", "dekuji", "děkuji", "dekuju", "děkuju", "dobre", "dobře",
    "fajn", "super", "pokracuj", "pokračuj", "pokracovat", "pokračovat",
    "dal", "dál", "dale", "dále", "ahoj", "cau", "čau", "nazdar",
    "prosim", "prosím", "vole", "jasny", "jasný", "hotovo",
    # Status-question words (2026-11 audit: a bare "stav?" BM25-matched a
    # branch name in another project's memory). These ask "where are we",
    # they carry no topic.
    "status", "update", "updates", "progress", "news", "stav", "stavu",
    "novinky", "novinka", "jak", "jde", "jdou", "kde", "tak", "uz", "už",
    # Bare imperatives that name an action but no topic (2026-11-14 audit:
    # "napiš test" counted "napiš" as the second informative term and routed
    # three unrelated test lessons). The English side mirrors the verbs
    # ``CONSCIENCE_STOPWORDS`` already drops ("add", "make", "use").
    "write", "show", "try", "napiš", "napis", "udělej", "udelej", "zkus",
    "ukaž", "ukaz", "přidej", "pridej", "dej", "mrkni",
}

# Unicode-aware word tokenizer: letters only (no digits, no underscore), so
# "pokračuj" stays one token instead of being chopped at the diacritic.
WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)

DEFAULT_PROMPT_CHARS = 600
DEFAULT_PROMPT_MAX_TERMS = 16
DEFAULT_PROMPT_MIN_TERMS = 2


def env_int(name: str, default: int) -> int:
    """Non-negative int from the environment; the default on a bad value."""
    try:
        return max(0, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


def prompt_gate_enabled() -> bool:
    return os.environ.get("MEMEE_BRIEF_PROMPT_GATE", "1") not in ("0", "false", "no")


def prompt_min_terms() -> int:
    """Per-prompt floor: ``max(MEMEE_BRIEF_MIN_SCORE, MEMEE_BRIEF_PROMPT_MIN_TERMS)``."""
    return max(
        env_int("MEMEE_BRIEF_MIN_SCORE", 1),
        env_int("MEMEE_BRIEF_PROMPT_MIN_TERMS", DEFAULT_PROMPT_MIN_TERMS),
    )


def cap_prompt(text: str) -> str:
    """The first ``MEMEE_BRIEF_PROMPT_CHARS`` chars of a prompt, cut at a word.

    A 20 KB prompt used to reach the search verbatim (3.5 s CPU against
    1.3 s) and its hundreds of terms cleared the foreign-project bar by
    sheer volume. The gist of a prompt is in its opening; the rest is
    detail the briefing cannot route on anyway.
    """
    if not text:
        return ""
    cap = env_int("MEMEE_BRIEF_PROMPT_CHARS", DEFAULT_PROMPT_CHARS)
    if not cap or len(text) <= cap:
        return text
    cut = text[:cap]
    space = cut.rfind(" ")
    if space >= cap // 2:
        cut = cut[:space]
    return cut


def prompt_terms(text: str, max_terms: int | None = None) -> set[str]:
    """Informative terms the prompt itself carries — no query expansion.

    Query expansion ("test" -> testing, unit, coverage …) is for recall of
    the search; counted here it let one word clear a two-term floor. The
    first ``max_terms`` (``MEMEE_BRIEF_PROMPT_MAX_TERMS``) distinct terms
    in order of appearance are kept.
    """
    if not text or not text.strip():
        return set()
    if max_terms is None:
        max_terms = env_int("MEMEE_BRIEF_PROMPT_MAX_TERMS", DEFAULT_PROMPT_MAX_TERMS)
    out: dict[str, None] = {}
    for tok in WORD_RE.findall(text):
        t = tok.lower()
        if len(t) < 3 or t in CONSCIENCE_STOPWORDS or t in CHITCHAT_FILLERS:
            continue
        out.setdefault(t, None)
        if max_terms and len(out) >= max_terms:
            break
    return set(out)


def hook_prompt_is_silent(prompt: str) -> bool:
    """True when a per-prompt briefing for ``prompt`` would route nothing.

    The floor ``smart_briefing(per_prompt=True)`` applies to Layer 1 is
    "fewer than :func:`prompt_min_terms` informative terms in the capped
    prompt". This counts the *whole* text instead: the caller may still
    strip harness blocks from it, and capping or stripping only ever removes
    terms, so a prompt silent here is silent in the router too -- the early
    exit can never hide a briefing the router would have given. An empty
    prompt is *not* silent (SessionStart still briefs the project), and the
    gate's kill switch turns the early exit off too.
    """
    if not prompt or not prompt.strip() or not prompt_gate_enabled():
        return False
    need = prompt_min_terms()
    return len(prompt_terms(prompt, max_terms=need)) < need
