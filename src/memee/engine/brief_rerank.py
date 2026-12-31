"""Cross-encoder relevance gate for the per-prompt briefing (server path).

Cosine similarity between a prompt and a memory's embedding separates
related from unrelated memories only weakly (measured 2026-11-22 on 40
LLM-judged hook pairs: AUC 0.66). A cross-encoder that reads the prompt and
the memory together does better on the same pairs (AUC 0.78), so when one is
configured the per-prompt semantic gate asks it instead of the cosine floor.

Off by default — nothing is downloaded and behaviour is unchanged until
``MEMEE_BRIEF_RERANK_MODEL`` names a model (a multilingual one: prompts are
not only English). The model loads once in the long-lived server process;
a load or scoring failure falls back to the cosine floor.

  MEMEE_BRIEF_RERANK_MODEL   hub id or local path; empty = off
  MEMEE_BRIEF_RERANK_MIN     minimum score (the model's 0–1 output) a routed
                             memory needs (default 0.002 — calibrate with
                             ``memee eval brief --mode semantic``)
  MEMEE_BRIEF_RERANK_CHARS   chars of the memory body the model reads (600)
"""

from __future__ import annotations

import logging
import os
import threading

logger = logging.getLogger("memee.brief_rerank")

DEFAULT_MIN = 0.002
DEFAULT_CHARS = 600

_LOCK = threading.Lock()
_MODEL = None
_MODEL_NAME = ""
_FAILED: set[str] = set()


def model_name() -> str:
    return os.environ.get("MEMEE_BRIEF_RERANK_MODEL", "").strip()


def min_score() -> float:
    try:
        return max(0.0, float(os.environ.get("MEMEE_BRIEF_RERANK_MIN", DEFAULT_MIN)))
    except ValueError:
        return DEFAULT_MIN


def _chars() -> int:
    try:
        return max(0, int(os.environ.get("MEMEE_BRIEF_RERANK_CHARS", DEFAULT_CHARS)))
    except ValueError:
        return DEFAULT_CHARS


def _load(name: str):
    """The cross-encoder for ``name``, cached; ``None`` when it cannot load."""
    global _MODEL, _MODEL_NAME
    if _MODEL is not None and _MODEL_NAME == name:
        return _MODEL
    if name in _FAILED:
        return None
    with _LOCK:
        if _MODEL is not None and _MODEL_NAME == name:
            return _MODEL
        try:
            from sentence_transformers import CrossEncoder

            model = CrossEncoder(name, max_length=512)
        except Exception as exc:
            logger.warning("brief rerank model %s did not load: %s", name, exc)
            _FAILED.add(name)
            return None
        _MODEL, _MODEL_NAME = model, name
        return model


def document_text(memory) -> str:
    title = getattr(memory, "title", "") or ""
    body = (getattr(memory, "content", "") or "")[: _chars()]
    return f"{title}\n{body}".strip()


def make_scorer(prompt: str):
    """``scorer(memory) -> float | None`` for one prompt, or ``None`` when no
    model is configured / loadable. Scores are cached per memory id for the
    life of the scorer (one briefing)."""
    name = model_name()
    if not name or not (prompt or "").strip():
        return None
    model = _load(name)
    if model is None:
        return None
    cache: dict = {}

    def scorer(memory):
        key = getattr(memory, "id", None) or id(memory)
        if key not in cache:
            try:
                with _LOCK:
                    out = model.predict(
                        [(prompt, document_text(memory))], show_progress_bar=False
                    )
                cache[key] = float(out[0])
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug("brief rerank scoring failed: %s", exc)
                cache[key] = None
        return cache[key]

    return scorer
