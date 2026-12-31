"""Embedding engine: local vector embeddings via sentence-transformers.

Config-driven (``MEMEE_EMBED_MODEL`` / ``MEMEE_EMBED_DIM``). The default is
Qwen/Qwen3-Embedding-0.6B truncated to 256 dims via Matryoshka Representation
Learning (MRL) — picked by empirical benchmark over the previous
all-MiniLM-L6-v2 384-dim default. Apache-2.0, local, no API keys.

Two encode modes matter for retrieval quality on instruct-tuned embedders
like Qwen3-Embedding:

  * **document** — plain encode. Used for stored memories (record path) and
    for clustering during import. ``embed_document`` / ``embed`` /
    ``embed_texts`` / ``embed_memory_text``.
  * **query** — encoded with the model's ``query`` instruct prompt (from its
    sentence-transformers config). Used search-side. ``embed_query``.

For models without a ``query`` prompt (e.g. all-MiniLM-L6-v2) the query mode
transparently falls back to a plain encode, so any sentence-transformers model
still works.

The model is lazy-loaded and optional: if it can't be loaded (not cached,
offline, sentence-transformers missing) every embed call returns an empty
vector and Memee degrades to BM25-only search.

MRL: after encoding we slice each vector to ``embed_dim`` and L2-renormalise.
When ``embed_dim`` >= the model's native dimension no truncation is applied.
"""

from __future__ import annotations

import logging
import math
import os
import threading

from memee.config import get_settings

logger = logging.getLogger(__name__)

_model = None
_model_name: str | None = None          # id/path the singleton was loaded with
_model_has_query_prompt = False         # cached: does it define a "query" prompt?
_model_lock = threading.Lock()
# One encode at a time: briefings run in threads and a GPU backend is not
# safe to drive from two of them.
_encode_lock = threading.Lock()
_model_load_failed = False

# ── Write-time embedding gate ───────────────────────────────────────────────
#
# quality_gate's write-time semantic dedup check (``_find_semantic_duplicate``)
# embeds every new memory to probe for a near-duplicate. That's the right
# trade-off in a long-lived process (``memee serve``, ``memee api``) where the
# model loads once and every later write/search reuses it — but a one-shot CLI
# call or a per-prompt hook pays the ~7s (cold) to ~40s (large corpus warm-up)
# model load synchronously on every single write, which is exactly the
# ``memee brief --fast`` trade-off documented in CLAUDE.md (~0.3s vs ~7s).
#
# ``_write_time_embedding_enabled`` is a process-local opt-in a long-lived
# server flips at startup (``enable_write_time_embedding``); callers that
# create memories (cli.py ``record``, mcp_server.py handlers, api write
# routes, engine.interview) read ``write_time_embedding_ok()`` and pass the
# result as ``check_semantic`` to ``run_quality_gate`` instead of always
# passing True. A memory written without an embedding is not lost — it is
# picked up by the nightly dream backfill (``dream._backfill_embeddings``,
# which runs before the semantic dedup pass) or ``memee embed``.
_write_time_embedding_enabled = False


def enable_write_time_embedding() -> None:
    """Opt this process into embedding memories at write time.

    Called once at startup by long-lived servers (``memee serve``,
    ``memee api``) — never by short-lived CLI commands or hooks.
    """
    global _write_time_embedding_enabled
    _write_time_embedding_enabled = True


def warm_model_async() -> threading.Thread | None:
    """Load the model on a daemon thread so the first write doesn't pay for it.

    A long-lived server calls this right after
    :func:`enable_write_time_embedding`. Without it the first write after a
    restart loads the model inside the request (~40 s cold, longer when the
    Hub lookups stall), which is past a remote MCP client's timeout: the
    client gives up while the write still lands. ``MEMEE_EMBED_WARMUP=0``
    turns it off. Failures are swallowed; ``get_model`` already records them.
    """
    if os.environ.get("MEMEE_EMBED_WARMUP", "1") == "0":
        return None

    def _warm() -> None:
        try:
            if get_model() is not None:
                _encode("warmup", is_query=False)
        except Exception:  # pragma: no cover - best effort
            pass

    t = threading.Thread(target=_warm, name="memee-embed-warmup", daemon=True)
    t.start()
    return t


def disable_write_time_embedding() -> None:
    """Undo :func:`enable_write_time_embedding` (mainly for tests)."""
    global _write_time_embedding_enabled
    _write_time_embedding_enabled = False


def write_time_embedding_ok() -> bool:
    """Whether the current process may load/call the embedding model on a
    memory write, right now.

    Resolution order:
      1. ``MEMEE_EMBED_AT_WRITE`` env var, if set — explicit override in
         either direction (``1``/``true``/``yes``/``on`` = allowed, anything
         else = not). Long-lived servers set this (in addition to the process
         flag below) so a reload subprocess that re-imports this module fresh
         still inherits the decision.
      2. The process-local flag set by :func:`enable_write_time_embedding`.
      3. Whether the model happens to already be warm in this process (e.g. a
         search already ran) — if so, embedding at write time costs nothing
         extra, so there's no reason to defer.

      Default (nothing set, nothing warm): ``False`` — never pay a cold model
      load inside a hook or a quick CLI call.
    """
    raw = os.environ.get("MEMEE_EMBED_AT_WRITE")
    if raw is not None:
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return _write_time_embedding_enabled or _model is not None


DEVICE_ENV = "MEMEE_EMBED_DEVICE"


def _model_load_kwargs() -> dict:
    """``SentenceTransformer`` kwargs: the device, and eager attention on MPS.

    Measured 2026-11-20 on Apple Silicon (torch MPS, Qwen3-Embedding-0.6B):
    a *single-text* encode with the default SDPA attention returns a vector
    whose cosine with the CPU result is ~0.25 — a different, wrong vector,
    deterministic run to run. Batches of 2+ (padded, so a real attention
    mask) are correct. Every per-memory write (``embed_memory_text``) and
    every search (``embed_query``) is a single-text encode, so on a Mac the
    stored corpus and the queries were both wrong while staying
    self-consistent: a memory's own title did not retrieve it (5 % rank@1
    vs 100 % on CPU). Eager attention on MPS matches CPU (cosine 0.999+).
    ``MEMEE_EMBED_DEVICE`` (``cpu`` / ``mps`` / ``cuda``) pins the device.
    """
    kwargs: dict = {}
    device = (os.environ.get(DEVICE_ENV) or "").strip()
    if device:
        kwargs["device"] = device
    on_mps = device.startswith("mps")
    if not device:
        try:
            import torch

            on_mps = bool(
                getattr(torch.backends, "mps", None)
                and torch.backends.mps.is_available()
                and not torch.cuda.is_available()
            )
        except Exception:
            on_mps = False
    if on_mps:
        kwargs["model_kwargs"] = {"attn_implementation": "eager"}
    return kwargs


def get_model():
    """Lazy-load the configured embedding model (downloads on first use if the
    HF cache is cold and offline mode is off).

    Thread-safe: two concurrent callers won't both kick off a download, which
    previously caused races on the HuggingFace cache directory. Double-checked
    locking keeps the fast-path lock-free after the first successful load.

    Reloads transparently if ``MEMEE_EMBED_MODEL`` changes between calls (the
    common case is a test overriding the model); a load failure is remembered
    per model id so a broken environment isn't retried forever.
    """
    global _model, _model_name, _model_has_query_prompt, _model_load_failed
    # sentence-transformers draws a tqdm bar per ``encode`` call whenever its
    # logger is at INFO or below. A long-lived server (root logger at INFO)
    # encodes one query per hook brief, which filled its log with bars.
    import logging as _logging

    _st_log = _logging.getLogger("sentence_transformers")
    if _st_log.getEffectiveLevel() < _logging.WARNING:
        _st_log.setLevel(_logging.WARNING)
    target = get_settings().embed_model
    if _model is not None and _model_name == target:
        return _model
    if _model_load_failed and _model_name == target:
        # Don't re-attempt forever on a broken environment for this same model.
        return None
    with _model_lock:
        if _model is not None and _model_name == target:  # Loaded while we waited.
            return _model
        if _model_load_failed and _model_name == target:
            return None
        try:
            from sentence_transformers import SentenceTransformer

            model = SentenceTransformer(target, **_model_load_kwargs())
            _model = model
            _model_name = target
            # A model advertises its query instruct prompt in its ST config
            # (Qwen3-Embedding does; MiniLM does not). Cache the answer so the
            # query path doesn't guess per call.
            prompts = getattr(model, "prompts", None) or {}
            _model_has_query_prompt = "query" in prompts
            _model_load_failed = False
            logger.info("Loaded embedding model: %s", target)
        except Exception as e:
            missing = isinstance(e, ModuleNotFoundError) and e.name == "sentence_transformers"
            # The plain install has no model on purpose: word search is the
            # documented default there, so it is not worth a warning per command.
            logger.log(
                logging.INFO if missing else logging.WARNING,
                f"Failed to load embedding model '{target}': {e}. "
                f"Vector search disabled. Install: pip install memee[vectors]"
            )
            _model = None
            _model_name = target
            _model_has_query_prompt = False
            _model_load_failed = True
            return None
    return _model


def _l2_normalize(vec: list[float]) -> list[float]:
    """Return the L2-normalised copy of ``vec`` (unchanged if zero-norm)."""
    norm = math.sqrt(sum(x * x for x in vec))
    if norm == 0.0:
        return vec
    return [x / norm for x in vec]


def _truncate(vec: list[float]) -> list[float]:
    """MRL truncation: slice to ``embed_dim`` then L2-renormalise.

    No-op when ``embed_dim`` >= native dimension (i.e. nothing to slice).
    Renormalisation matters because a slice of a unit vector is no longer unit
    length, and the cosine/dot-product search path assumes normalised rows.
    """
    dim = get_settings().embed_dim
    if dim <= 0 or len(vec) <= dim:
        return vec
    return _l2_normalize(vec[:dim])


_GPU_CACHE_LIMIT = 512 * 2**20


def _release_gpu_cache() -> None:
    """Give back what the Metal allocator keeps after texts of many lengths.

    It caches a buffer per shape and never returns them: 40 notes grew a
    server from 1.8 to 7.6 GB. Called under ``_encode_lock``."""
    try:
        import torch

        if not torch.backends.mps.is_available():
            return
        cached = torch.mps.driver_allocated_memory() - torch.mps.current_allocated_memory()
        if cached > _GPU_CACHE_LIMIT:
            torch.mps.empty_cache()
    except Exception:  # pragma: no cover - best effort
        pass


def _encode(text: str, *, is_query: bool) -> list[float]:
    """Encode one string in the requested mode, applying MRL truncation."""
    model = get_model()
    if model is None:
        return []
    try:
        kwargs = {"normalize_embeddings": True}
        if is_query and _model_has_query_prompt:
            kwargs["prompt_name"] = "query"
        with _encode_lock:
            embedding = model.encode(text, **kwargs)
            _release_gpu_cache()
        return _truncate(embedding.tolist())
    except Exception as e:
        logger.warning(f"Embedding failed: {e}")
        return []


def _encode_batch(texts: list[str], *, is_query: bool) -> list[list[float]]:
    """Encode a batch in the requested mode, applying MRL truncation per row."""
    if not texts:
        return []
    model = get_model()
    if model is None:
        return [[] for _ in texts]
    try:
        kwargs = {"normalize_embeddings": True, "batch_size": 64}
        if is_query and _model_has_query_prompt:
            kwargs["prompt_name"] = "query"
        with _encode_lock:
            embeddings = model.encode(texts, **kwargs)
            _release_gpu_cache()
        return [_truncate(e.tolist()) for e in embeddings]
    except Exception as e:
        logger.warning(f"Batch embedding failed: {e}")
        return [[] for _ in texts]


# ── Public API ──


def embed_document(text: str) -> list[float]:
    """Embed one text as a stored document. Returns a vector or empty list."""
    return _encode(text, is_query=False)


def embed_query(text: str) -> list[float]:
    """Embed one search query.

    Uses the model's ``query`` instruct prompt when it defines one (Qwen3-
    Embedding); falls back to a plain document encode otherwise (MiniLM), so
    any sentence-transformers model works.
    """
    return _encode(text, is_query=True)


def embed_text(text: str, is_query: bool = False) -> list[float]:
    """Back-compat single-text embed. Document mode by default.

    Existing callers (record path, dedup, clustering) keep document semantics;
    pass ``is_query=True`` for query semantics, or prefer ``embed_query``.
    """
    return _encode(text, is_query=is_query)


def embed_texts(texts: list[str], is_query: bool = False) -> list[list[float]]:
    """Back-compat batch embed. Document mode by default. Empty lists if the
    model is unavailable."""
    return _encode_batch(texts, is_query=is_query)


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Compute cosine similarity between two normalized vectors.

    With normalized vectors, cosine similarity = dot product.
    """
    if not a or not b or len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


def embed_memory_text(
    title: str, content: str, tags: list[str] | None = None, *, gloss: str | None = None,
) -> list[float]:
    """Create a document embedding from memory fields (record/index path).

    ``gloss`` (``Memory.summary``, see ``engine/gloss``) is the note in the
    user's other language: the vector is then the mean of both, so a question
    in either language comes near it.
    """
    parts = [title]
    if content and content != title:
        parts.append(content[:500])
    if tags:
        parts.append("Tags: " + ", ".join(tags))
    vec = embed_document(" ".join(parts))
    other = embed_document(gloss) if vec and gloss else []
    if len(other) != len(vec):
        return vec
    both = [
        [x / (sum(y * y for y in v) ** 0.5 or 1.0) for x in v] for v in (vec, other)
    ]
    mean = [a + b for a, b in zip(*both)]
    norm = sum(x * x for x in mean) ** 0.5 or 1.0
    return [x / norm for x in mean]
