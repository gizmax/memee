"""Voice card — the user's writing style, learned from their own words.

A persona that knows *facts* about someone but writes nothing like them fails
the only demo that matters: "draft this email for me". Identity is half the
job; the other half is register — which languages they mix, how long their
sentences run, whether they instruct or ask, whether they decorate.

So this module distils a **voice card** from the text the user themselves
wrote, as it already sits in the store:

  * ``Episode`` rows — the episodic timeline they dictate (``engine/episodes``);
  * memories with ``source_type == "human"`` — what they typed, not what an
    agent minted (``llm``/``import`` rows are somebody else's prose);
  * ``ProfileFact`` bodies — short, but unmistakably theirs.

(The USER turns of imported conversations would be the richest source of all,
but the importer consolidates them into third-person knowledge and does not
keep the raw turns, so there is nothing to read.)

Two tiers, and the first one always runs:

  **Heuristic** (no model, no network) — language mix by stop-word/diacritic
  scoring over a small table, mean sentence length, message brevity, directive
  vs. polite vs. hedging markers, exclamation/emoji density, and the most
  frequent distinctive bigrams. Everything is measured, nothing is assumed:
  the vocabulary tables are per-language, not per-profession, so a lawyer
  dictating case notes and an engineer pasting stack traces are both scored on
  the same axes.

  **LLM** (optional, local, opt-in) — the same statistics plus a handful of
  short excerpts handed to a local OpenAI-compatible endpoint
  (``engine/llm_extract.chat_completion``, oMLX by default) which rewrites them
  as 3-4 imitable bullets. Any failure — endpoint down, timeout, garbage reply
  — falls back to the heuristic bullets. The model is never required, and
  ``build_persona`` does not call it unless asked.

Privacy is inherited, not re-invented: the corpus is brain-scoped, personal
episodes are withheld unless ``include_personal``, and every excerpt is
secret- and PII-redacted before it is counted, quoted, or sent anywhere.

The card renders as one ``## How they write`` section, and only when there is
enough of the user's own text to say anything honest — below
``MIN_VOICE_WORDS`` the section is omitted silently rather than inventing a
style from three sentences.
"""

from __future__ import annotations

import os
import re
import statistics
from collections import Counter

from sqlalchemy.orm import Session

from memee.storage.models import Memory

# Below this many words of the user's own text there is no honest signal —
# render nothing rather than describe a style from three sentences.
_DEFAULT_MIN_WORDS = 300

# How much text to read at all. A voice card is a handful of ratios; reading
# a hundred documents settles them, reading ten thousand only costs time.
_MAX_DOCS = 400
_MAX_DOC_CHARS = 4000

# Excerpts handed to the optional LLM tier.
_LLM_SAMPLES = 8
_LLM_SAMPLE_CHARS = 320


def min_voice_words() -> int:
    """Signal floor, env-tunable via ``MEMEE_VOICE_MIN_WORDS``."""
    raw = (os.environ.get("MEMEE_VOICE_MIN_WORDS") or "").strip()
    if not raw:
        return _DEFAULT_MIN_WORDS
    try:
        return max(0, int(raw))
    except ValueError:
        return _DEFAULT_MIN_WORDS


# ── Language detection ────────────────────────────────────────────────────
#
# A tiny, data-driven table: stop words that are frequent *and* reasonably
# discriminating, plus characters that only a few alphabets carry. Adding a
# language is a data change, not a code change — Memee has to work for a
# Czech lawyer and a Spanish doctor alike, so nothing here may be tuned to
# one person or one profession.

_LANG_NAMES = {
    "cs": "Czech",
    "sk": "Slovak",
    "en": "English",
    "de": "German",
    "fr": "French",
    "es": "Spanish",
    "pl": "Polish",
}

_LANG_STOPWORDS: dict[str, set[str]] = {
    "en": {
        "the", "and", "is", "of", "to", "in", "that", "it", "for", "with",
        "on", "this", "are", "was", "be", "have", "not", "but", "from",
        "you", "we", "they", "as", "at", "or", "if", "can", "will", "would",
        "should", "there", "what", "when", "how", "does", "just", "about",
    },
    "cs": {
        "je", "se", "že", "jsem", "jsme", "není", "ale", "pro", "jak",
        "který", "nebo", "už", "tak", "aby", "když", "ještě", "více",
        "jen", "také", "při", "před", "protože", "musí", "musíme", "jsou",
        "byl", "bylo", "má", "mám", "tady", "vždycky", "hned",
    },
    "sk": {
        "sa", "som", "nie", "ako", "čo", "ktorý", "sme", "byť", "alebo",
        "keď", "ešte", "viac", "tiež", "aj", "však", "musí", "sú", "bol",
    },
    "de": {
        "der", "die", "das", "und", "ist", "nicht", "ein", "eine", "zu",
        "den", "mit", "auf", "für", "von", "dem", "sich", "auch", "aber",
        "wenn", "werden", "kann", "wir", "ich",
    },
    "fr": {
        "le", "la", "les", "et", "est", "des", "une", "pour", "que", "qui",
        "dans", "pas", "sur", "avec", "nous", "vous", "plus", "être", "ce",
        "au", "je", "mais",
    },
    "es": {
        "el", "los", "las", "y", "es", "un", "una", "para", "que", "en",
        "no", "con", "por", "su", "más", "como", "pero", "este", "está",
        "yo", "muy",
    },
    "pl": {
        "jest", "nie", "się", "że", "do", "na", "które", "ale", "przez",
        "jak", "tylko", "już", "być", "oraz", "czy", "bardzo",
    },
}

# Characters that strongly implicate one alphabet (weighted like a stop-word
# hit each, capped per document so a single accented name cannot swing a doc).
_LANG_CHARS: dict[str, set[str]] = {
    "cs": set("ěřůťďň"),
    "sk": set("ĺŕôäľ"),
    "pl": set("ąćęłńśźż"),
    "de": set("äöüß"),
    "fr": set("àâçèêëîïôùûœ"),
    "es": set("ñ¿¡"),
}

_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
_SENT_SPLIT_RE = re.compile(r"[.!?…]+|\n+")
_EMOJI_RE = re.compile(
    "["
    "\U0001f000-\U0001faff"
    "\U00002600-\U000027bf"
    "\U00002190-\U000021ff"
    "\U0000fe0f"
    "]"
)

# Tone markers. Multilingual and profession-neutral: "must" and "musí" say the
# same thing whether the sentence is about a deposition or a deployment.
_DIRECTIVE = (
    "must", "never", "always", "don't", "do not", "avoid", "make sure",
    "need to", "ensure", "stop ", "no,",
    "musí", "musíš", "musíme", "nikdy", "vždy", "vždycky", "nepoužívej",
    "pozor", "je třeba", "neděl", "zásadně",
)
_POLITE = (
    "please", "thanks", "thank you", "could you", "would you mind", "kindly",
    "prosím", "díky", "děkuji", "mohl bys", "mohla bys", "kdybys",
)
_HEDGE = (
    "maybe", "perhaps", "possibly", "i think", "i guess", "probably",
    "it seems", "sort of", "kind of",
    "asi", "možná", "spíš", "myslím", "nejspíš", "tak nějak",
)


def _clip(text: str) -> str:
    text = (text or "").strip()
    return text[:_MAX_DOC_CHARS]


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower())


def _language_scores(docs: list[str]) -> dict[str, float]:
    """Weight per language across the corpus, normalised to shares."""
    scores: Counter[str] = Counter()
    for doc in docs:
        words = _words(doc)
        if not words:
            continue
        for lang, stops in _LANG_STOPWORDS.items():
            hits = sum(1 for w in words if w in stops)
            if hits:
                scores[lang] += hits
        lower = doc.lower()
        for lang, chars in _LANG_CHARS.items():
            # Capped per document: one accented surname must not decide a
            # language, a page of diacritics should.
            char_hits = min(len(words) // 4 + 1, sum(lower.count(c) for c in chars))
            if char_hits:
                scores[lang] += char_hits
    total = sum(scores.values())
    if not total:
        return {}
    return {lang: hits / total for lang, hits in scores.items()}


# ── Corpus ────────────────────────────────────────────────────────────────


def collect_user_text(
    session: Session,
    *,
    include_personal: bool = False,
    redact: bool = True,
    limit: int = _MAX_DOCS,
) -> list[str]:
    """The user's own prose, brain-scoped, realm-filtered and redacted.

    Three sources, in the order they carry voice: episodes (dictated), memories
    the user authored themselves (``source_type == "human"``), and profile
    facts. Agent-minted (``llm``) and imported rows are deliberately excluded —
    they are somebody else's sentences and would teach the persona to imitate a
    model.
    """
    from memee.redaction import redact_pii, redact_secrets

    def _scrub(text: str) -> str:
        text = redact_secrets(text or "")
        return redact_pii(text, level="internal") if redact else text

    docs: list[str] = []

    # 1. Episodes — the user narrating what happened.
    try:
        from memee.engine.episodes import timeline

        for ep in timeline(
            session, include_personal=include_personal, limit=limit
        ):
            parts = [
                p for p in (ep.title, ep.summary, ep.detail, ep.outcome) if p
            ]
            if parts:
                docs.append(_clip(_scrub("\n".join(parts))))
    except Exception:  # pragma: no cover — a voice card never breaks a persona
        pass

    # 2. Memories the user typed themselves.
    try:
        from memee.engine.realm_filter import sharing_filters
        from memee.storage.brains import active_brain
        from memee.storage.staging import active_memories

        q = active_brain(
            active_memories(
                session.query(Memory).filter(Memory.source_type == "human")
            )
        )
        for clause in sharing_filters(session, include_personal=include_personal):
            q = q.filter(clause)
        rows = (
            q.order_by(Memory.created_at.desc())
            .limit(max(1, limit))
            .all()
        )
        for m in rows:
            parts = [p for p in (m.title, m.content) if p]
            if parts:
                docs.append(_clip(_scrub("\n".join(parts))))
    except Exception:  # pragma: no cover
        pass

    # 3. Profile facts — short, but unmistakably the user's own words.
    try:
        from memee.engine.profile import get_profile

        for fact in get_profile(session):
            body = (fact.content or "").strip()
            if body:
                docs.append(_clip(_scrub(body)))
    except Exception:  # pragma: no cover
        pass

    return [d for d in docs if d]


# ── Heuristic tier ────────────────────────────────────────────────────────


def analyze(docs: list[str]) -> dict:
    """Measured style statistics over a corpus of the user's own documents."""
    joined = "\n".join(docs)
    all_words = _words(joined)
    word_count = len(all_words)

    sentences = [
        s.strip() for s in _SENT_SPLIT_RE.split(joined) if len(s.strip()) > 1
    ]
    sent_lengths = [len(_words(s)) for s in sentences]
    sent_lengths = [n for n in sent_lengths if n]
    avg_sentence = statistics.mean(sent_lengths) if sent_lengths else 0.0

    doc_lengths = [len(_words(d)) for d in docs] or [0]
    median_doc = statistics.median(doc_lengths)

    lower = joined.lower()
    per_1k = (1000.0 / word_count) if word_count else 0.0
    directive = sum(lower.count(m) for m in _DIRECTIVE) * per_1k
    polite = sum(lower.count(m) for m in _POLITE) * per_1k
    hedge = sum(lower.count(m) for m in _HEDGE) * per_1k
    emoji = len(_EMOJI_RE.findall(joined)) * per_1k
    exclamations = joined.count("!")
    questions = joined.count("?")
    sentence_n = max(1, len(sentences))

    langs = sorted(_language_scores(docs).items(), key=lambda kv: -kv[1])

    return {
        "documents": len(docs),
        "words": word_count,
        "languages": langs,
        "avg_sentence_words": round(avg_sentence, 1),
        "median_doc_words": round(float(median_doc), 1),
        "directive_per_1k": round(directive, 2),
        "polite_per_1k": round(polite, 2),
        "hedge_per_1k": round(hedge, 2),
        "emoji_per_1k": round(emoji, 2),
        "exclamation_per_sentence": round(exclamations / sentence_n, 3),
        "question_per_sentence": round(questions / sentence_n, 3),
        "signature_phrases": signature_phrases(docs, langs),
    }


def signature_phrases(docs: list[str], langs: list[tuple[str, float]]) -> list[str]:
    """The most frequent bigrams whose words are both content words.

    Stop words for every language the corpus actually uses are removed first,
    so what survives is the user's own recurring vocabulary — "quality gate",
    "odvolací soud", "post-op review" — whatever their field happens to be.
    """
    stops: set[str] = set()
    for lang, share in langs:
        if share >= 0.05:
            stops |= _LANG_STOPWORDS.get(lang, set())
    if not stops:
        for s in _LANG_STOPWORDS.values():
            stops |= s

    counts: Counter[str] = Counter()
    for doc in docs:
        words = [w for w in _words(doc) if len(w) > 2]
        for a, b in zip(words, words[1:]):
            if a in stops or b in stops:
                continue
            counts[f"{a} {b}"] += 1
    return [phrase for phrase, n in counts.most_common(5) if n >= 3]


def _heuristic_bullets(stats: dict) -> list[str]:
    """Crisp, imitable bullets from the measured statistics."""
    bullets: list[str] = []

    # Language mix.
    langs = [
        (lang, share) for lang, share in stats.get("languages", [])
        if share >= 0.15
    ][:2]
    if len(langs) >= 2:
        names = " and ".join(_LANG_NAMES.get(l, l) for l, _ in langs)
        bullets.append(
            f"Writes in {names}, switching freely — mirror whichever language "
            "they open in."
        )
    elif len(langs) == 1:
        bullets.append(
            f"Writes in {_LANG_NAMES.get(langs[0][0], langs[0][0])}."
        )

    # Sentence length + brevity.
    avg = stats.get("avg_sentence_words") or 0
    median_doc = stats.get("median_doc_words") or 0
    if avg:
        if avg < 12:
            shape = f"Short, direct sentences (~{avg:.0f} words)"
        elif avg <= 22:
            shape = f"Medium-length sentences (~{avg:.0f} words)"
        else:
            shape = f"Long, layered sentences (~{avg:.0f} words)"
        if median_doc and median_doc < 60:
            shape += f"; keeps whole messages brief (median ~{median_doc:.0f} words)"
        elif median_doc:
            shape += f"; writes at length (median ~{median_doc:.0f} words)"
        bullets.append(shape + ".")

    # Tone.
    directive = stats.get("directive_per_1k", 0.0)
    polite = stats.get("polite_per_1k", 0.0)
    hedge = stats.get("hedge_per_1k", 0.0)
    if directive >= 6 and directive > polite:
        tone = "Directive and opinionated — states what to do rather than what might be done"
    elif polite >= 4 and polite >= directive:
        tone = "Polite and asking rather than instructing"
    elif hedge >= 6:
        tone = "Hedges and qualifies — prefers 'probably' to 'definitely'"
    else:
        tone = "Neutral, matter-of-fact tone"
    if hedge < 2 and directive >= 3:
        tone += "; rarely hedges"
    bullets.append(tone + ".")

    # Decoration.
    emoji = stats.get("emoji_per_1k", 0.0)
    excl = stats.get("exclamation_per_sentence", 0.0)
    question = stats.get("question_per_sentence", 0.0)
    if emoji >= 2 or excl >= 0.12:
        bullets.append(
            "Uses emoji and exclamation marks for emphasis — plain prose reads "
            "cold to them."
        )
    else:
        bullets.append("Plain prose — almost no emoji or exclamation marks.")
    if question >= 0.2:
        bullets.append("Asks a lot of questions; expects to be asked back.")

    phrases = stats.get("signature_phrases") or []
    if len(phrases) >= 2:
        quoted = ", ".join(f'"{p}"' for p in phrases[:4])
        bullets.append(f"Recurring phrases: {quoted}.")

    return bullets[:6]


# ── LLM tier (optional, local, opt-in) ────────────────────────────────────

_VOICE_SYSTEM = (
    "You describe ONE person's writing style so that another AI can write in "
    "their voice. The person may work in ANY field — law, medicine, "
    "accounting, teaching, trades, engineering — so describe HOW they write, "
    "never what they write about, and never guess at their profession. You "
    "are given measured statistics about their text plus a few short excerpts "
    "of it.\n\n"
    "Reply with 3-4 lines, each starting with '- ', each one short, concrete "
    "and imitable (language(s) used, sentence shape, register, habits). No "
    "preamble, no summary line, no markdown headings."
)


def build_voice_messages(stats: dict, samples: list[str]) -> list[dict]:
    """Chat messages asking a local model to phrase the voice card."""
    langs = ", ".join(
        f"{_LANG_NAMES.get(lang, lang)} {share:.0%}"
        for lang, share in (stats.get("languages") or [])[:3]
    ) or "unknown"
    facts = [
        f"languages: {langs}",
        f"mean sentence length: {stats.get('avg_sentence_words')} words",
        f"median message length: {stats.get('median_doc_words')} words",
        f"directive markers per 1000 words: {stats.get('directive_per_1k')}",
        f"politeness markers per 1000 words: {stats.get('polite_per_1k')}",
        f"hedging markers per 1000 words: {stats.get('hedge_per_1k')}",
        f"emoji per 1000 words: {stats.get('emoji_per_1k')}",
        f"exclamation marks per sentence: {stats.get('exclamation_per_sentence')}",
        f"questions per sentence: {stats.get('question_per_sentence')}",
    ]
    phrases = stats.get("signature_phrases") or []
    if phrases:
        facts.append("recurring phrases: " + ", ".join(phrases))

    excerpt_block = "\n".join(f"- {s}" for s in samples[:_LLM_SAMPLES])
    user = (
        "Measured statistics:\n"
        + "\n".join(f"- {f}" for f in facts)
        + "\n\nExcerpts of their own writing:\n"
        + (excerpt_block or "(none available)")
    )
    return [
        {"role": "system", "content": _VOICE_SYSTEM},
        {"role": "user", "content": user},
    ]


def parse_voice_reply(reply: str, *, limit: int = 4) -> list[str]:
    """Bullets out of a model reply, tolerant of thinking preambles/fences."""
    bullets: list[str] = []
    for raw in (reply or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("```"):
            continue
        if line[0] in "-*•":
            line = line[1:].strip()
        elif re.match(r"^\d+[.)]\s", line):
            line = re.sub(r"^\d+[.)]\s*", "", line).strip()
        else:
            # Prose from a thinking model, or a heading — not a bullet.
            continue
        line = line.strip("*_ ").replace("\t", " ")
        if len(line) < 8:
            continue
        bullets.append(line[:220])
        if len(bullets) >= limit:
            break
    return bullets


def _llm_bullets(stats: dict, samples: list[str], **kwargs) -> list[str]:
    """3-4 refined bullets from a local model, or ``[]`` on any failure."""
    from memee.engine.llm_extract import chat_completion

    try:
        reply = chat_completion(
            build_voice_messages(stats, samples),
            retries=kwargs.pop("retries", 0),
            **kwargs,
        )
    except Exception:
        return []
    return parse_voice_reply(reply)


# ── Public entry point ────────────────────────────────────────────────────


def distill_voice(
    session: Session,
    *,
    use_llm: bool = True,
    include_personal: bool = False,
    redact: bool = True,
    min_words: int | None = None,
    **llm_kwargs,
) -> dict | None:
    """The voice card, or ``None`` when the store holds too little of the user's
    own writing to say anything honest.

    Returns ``{"bullets": [...], "source": "heuristic" | "llm", **stats}``.
    The heuristic tier always runs; ``use_llm`` only decides whether a local
    model is given a chance to phrase the same statistics better, and any
    failure there falls back to the heuristic bullets.
    """
    docs = collect_user_text(
        session, include_personal=include_personal, redact=redact
    )
    if not docs:
        return None

    stats = analyze(docs)
    floor = min_voice_words() if min_words is None else max(0, int(min_words))
    if stats["words"] < floor:
        return None

    bullets = _heuristic_bullets(stats)
    source = "heuristic"
    if use_llm:
        samples = [
            " ".join(d.split())[:_LLM_SAMPLE_CHARS]
            for d in docs[:_LLM_SAMPLES]
        ]
        refined = _llm_bullets(stats, samples, **llm_kwargs)
        if len(refined) >= 3:
            bullets, source = refined, "llm"

    if not bullets:
        return None
    return {**stats, "bullets": bullets, "source": source}


def render_voice(voice: dict | None) -> list[str]:
    """The ``## How they write`` section as markdown lines (empty when None)."""
    if not voice or not voice.get("bullets"):
        return []
    lines = [
        "## How they write",
        "Their voice — match it when drafting anything in their name:",
    ]
    lines.extend(f"- {b}" for b in voice["bullets"])
    lines.append("")
    return lines
