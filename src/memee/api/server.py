"""Runnable entrypoint for the Memee REST API.

``memee.api.app`` has existed since v0.1 but nothing ever served it —
``uvicorn`` was in the ``api`` extra and had zero call sites in ``src/``,
so the only way to run the API was to know the ASGI path by heart. This
module closes that gap:

    memee api --host 127.0.0.1 --port 7878
    python -m memee.api --port 8000

Binding
-------

The default host is loopback, on purpose. The read surface is unauthenticated
(see ``api/routes/api_v1.py``) and the write surface requires ``MEMEE_TOKEN``;
binding off-loopback without a token would publish the whole knowledge base
to the LAN. :func:`run` refuses that combination unless ``allow_insecure`` is
set, mirroring the guard ``memee serve --transport http`` already applies.
"""

from __future__ import annotations

import os

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 7878

#: Same env var the MCP HTTP transport uses — one token, both surfaces.
TOKEN_ENV = "MEMEE_TOKEN"

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


class ApiConfigError(RuntimeError):
    """Refusing to start: the requested binding would expose the DB."""


def _require_uvicorn():
    try:
        import uvicorn  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - depends on install extras
        raise ApiConfigError(
            "The REST API needs the `api` extra. Install it with:\n"
            '    pip install "memee[api]"'
        ) from exc
    return uvicorn


def check_binding(host: str, *, allow_insecure: bool = False) -> None:
    """Raise :class:`ApiConfigError` for an unsafe off-loopback bind."""
    if allow_insecure or host in _LOOPBACK:
        return
    if os.environ.get(TOKEN_ENV, "").strip():
        return
    raise ApiConfigError(
        f"Refusing to bind {host} without {TOKEN_ENV}: the GET endpoints are "
        f"unauthenticated, so this would publish the whole knowledge base to "
        f"the network. Set {TOKEN_ENV}=… (it also unlocks the write endpoints) "
        f"or pass --allow-insecure if the interface is already private."
    )


def build_app():
    """Import and return the FastAPI app (lazy — FastAPI is an extra)."""
    try:
        from memee.api.app import app  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - depends on install extras
        raise ApiConfigError(
            "The REST API needs the `api` extra. Install it with:\n"
            '    pip install "memee[api]"'
        ) from exc
    return app


def run(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    *,
    reload: bool = False,
    log_level: str = "info",
    allow_insecure: bool = False,
) -> None:
    """Serve the REST API with uvicorn. Blocks until interrupted."""
    check_binding(host, allow_insecure=allow_insecure)
    uvicorn = _require_uvicorn()
    # Validate the app imports *before* uvicorn starts, so a missing
    # extra fails with our message instead of a uvicorn stack trace.
    build_app()
    uvicorn.run(
        "memee.api.app:app",
        host=host,
        port=int(port),
        reload=reload,
        log_level=log_level,
    )
