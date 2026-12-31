"""FastAPI application — Memee REST API.

The web dashboard at port 7878 was removed in v2.0.0. What remains is a
JSON API for integrations, in two layers:

* ``routes/api_v1.py`` — GET only, unauthenticated, meant for loopback.
* ``routes/api_v1_write.py`` — record / validate / invalidate / retire /
  context write, each requiring ``Authorization: Bearer <MEMEE_TOKEN>``.
  With no token configured the write routes answer 403 and the read
  surface is unaffected.

The CLI is the primary interface for humans; agents talk to Memee via
MCP. This is for callers that speak neither.

Run it with ``memee api`` / ``python -m memee.api`` (see ``api/server.py``).
Install the optional ``api`` extra first — it's not in the base
dependency set:

    pip install "memee[api]"
"""

import logging
import traceback

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from memee.api.routes.api_v1 import router as api_router
from memee.api.routes.api_v1_write import router as write_router
from memee.api.routes.inbox import router as inbox_router

logger = logging.getLogger("memee.api")

app = FastAPI(
    title="Memee",
    description="Institutional Memory for AI Agent Companies",
    version="0.1.0",
)

# CORS — the native desktop app (and any local browser tooling) runs a
# webview on localhost / a custom scheme and talks to this API on localhost.
# Without an Access-Control-Allow-Origin the browser blocks even GETs from
# that webview. We echo any localhost / 127.0.0.1 origin (any port), plus the
# schemes desktop webviews use (Tauri, and app://). No wildcard: the regex
# only ever matches loopback and the desktop shell, matching the API's own
# "loopback is the trust boundary" posture.
_LOCAL_ORIGIN_RE = (
    r"^(https?://(localhost|127\.0\.0\.1)(:\d+)?"
    r"|tauri://localhost"
    r"|https?://tauri\.localhost"
    r"|app://.*)$"
)
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=_LOCAL_ORIGIN_RE,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Global catch-all: log full traceback server-side, return clean JSON.

    Without this, any engine exception bubbling out of a route returns a
    500 with the entire Python traceback as the response body — leaking
    internals to the client.
    """
    logger.error(
        "unhandled in %s: %s\n%s",
        request.url.path,
        exc,
        traceback.format_exc(),
    )
    return JSONResponse(
        status_code=500,
        content={"error": "internal_server_error", "detail": str(exc)},
    )


app.include_router(api_router, prefix="/api/v1")
app.include_router(write_router, prefix="/api/v1")
app.include_router(inbox_router, prefix="/api/v1")
