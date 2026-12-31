"""LLM-backed extraction for `memee import --llm` (docs/import-history.md).

The regex heuristics in ``transcript.py`` mine a *live* Claude Code session
well — corrections are dense and well-shaped there. But a decade of ChatGPT /
Claude history is different: the signal is a few real project decisions buried
in three thousand recipes, jokes and news chats. Regex can't tell "we chose
Contoso's magenta over the safe navy because salience testing said so" from
"how do I pickle tomatoes". A model can.

So phase 3 of the import hands each *relevant* conversation (already filtered
by :mod:`import_history`) to a local LLM and asks for a tight JSON of the only
three things worth keeping — decisions, facts, lessons — plus which project it
belongs to. The endpoint is OpenAI-compatible and points at a local **oMLX**
server by default: a model on the user's own machine, so no tokens are spent and no
history leaves the machine.

Design constraints that shape this module:

* **Never crash the import.** Every failure mode — endpoint down, timeout,
  garbage response, non-JSON, wrong shape — returns ``None`` (the caller skips
  that one conversation and logs it). A 3,000-conversation batch cannot die on
  the one that made the model sulk.
* **Thinking models.** The default model narrates before it answers ("Let me
  look at this… okay, the key decision is…") and only *then* emits JSON. We
  ask for JSON-only, but we also parse defensively: scan for the last complete
  ``{...}`` object in the reply and take that. See :func:`extract_json`.
* **Monkeypatch seam.** Tests replace :func:`extract` wholesale so the suite
  never touches a real endpoint. Keep :func:`extract` the single entry point.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from memee.engine.import_history import Conversation

logger = logging.getLogger(__name__)

# Bound what we hand the model. The relevant signal in a conversation lives in
# its opening ask and its conclusions, not in a megabyte of pasted logs; and a
# local model's context is finite.
_MAX_PROMPT_CHARS = 12_000
_MAX_TURNS = 40


class LLMError(RuntimeError):
    """The endpoint could not be reached or returned an unusable reply."""


@dataclass
class Extraction:
    """The condensed knowledge one conversation yielded."""

    project: str | None = None
    decisions: list[str] = field(default_factory=list)
    facts: list[str] = field(default_factory=list)
    lessons: list[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not (self.decisions or self.facts or self.lessons)

    def as_dict(self) -> dict:
        return {
            "project": self.project,
            "decisions": list(self.decisions),
            "facts": list(self.facts),
            "lessons": list(self.lessons),
        }


# ── API-key resolution ────────────────────────────────────────────────────


def is_loopback_url(base_url: str | None) -> bool:
    """True when ``base_url``'s host is this machine (``localhost``,
    ``127.0.0.0/8``, ``::1``). Anything unparseable is *not* loopback."""
    if not base_url:
        return False
    try:
        import ipaddress
        from urllib.parse import urlsplit

        host = (urlsplit(base_url).hostname or "").strip().lower()
    except Exception:
        return False
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _omlx_api_key() -> str:
    try:
        from pathlib import Path

        cfg = Path.home() / ".omlx" / "settings.json"
        if cfg.exists():
            data = json.loads(cfg.read_text(encoding="utf-8"))
            key = (data.get("auth") or {}).get("api_key")
            if isinstance(key, str) and key.strip():
                return key.strip()
    except Exception as exc:  # pragma: no cover — best-effort only
        logger.debug("could not read oMLX api_key: %s", exc)
    return ""


def resolve_api_key(explicit: str | None = None, base_url: str | None = None) -> str:
    """The API key for ``base_url``: the explicit value, else
    ``settings.llm_api_key``, else — **only when ``base_url`` is a loopback
    address** — ``~/.omlx/settings.json`` → ``auth.api_key``. Empty string if
    none found (a local endpoint may not need one).

    The oMLX key belongs to the oMLX server on this machine. It used to be
    sent as a Bearer token to whatever ``base_url`` the caller named, so a
    drain pointed at a LAN/tailnet GPU box leaked it there on every request.
    ``base_url=None`` means "the configured ``settings.llm_base_url``".
    """
    if explicit:
        return explicit
    from memee.config import settings

    if settings.llm_api_key:
        return settings.llm_api_key
    target = base_url if base_url is not None else settings.llm_base_url
    if is_loopback_url(target):
        return _omlx_api_key()
    return ""


@dataclass(frozen=True)
class Endpoint:
    """One OpenAI-compatible endpoint: where, which model, which key.

    A primary and a fallback are two *different* servers, so each carries its
    own model name and its own key — sending the primary's model or key to
    the fallback is exactly the bug this type exists to prevent. ``repr``
    never shows the key.
    """

    base_url: str
    model: str
    api_key: str = field(default="", repr=False)
    role: str = "primary"

    def headers(self) -> dict:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    reason: str = ""

    def __bool__(self) -> bool:  # ``if probe_endpoint(ep):`` reads naturally
        return self.ok


#: Default wall budget of one liveness probe. A probe that waits as long as a
#: completion is not a probe.
PROBE_TIMEOUT_SECONDS = 5.0


def _model_matches(wanted: str, served: list[str]) -> bool:
    w = (wanted or "").strip().lower()
    return any(w == (s or "").strip().lower() for s in served)


def probe_endpoint(endpoint: Endpoint, *, timeout: float | None = None) -> ProbeResult:
    """Cheap liveness probe: ``GET {base}/models`` with the endpoint's own key.

    * reachable and the model is listed → ok;
    * listed, but the server says it sleeps (vLLM ``/is_sleeping``) → not ok;
    * reachable but the model is not listed → not ok (a fallback serving a
      different model would fail every job anyway — say so up front);
    * ``/models`` missing (404/405/501) or unparseable → one short trivial
      completion (no retries) as the fallback check;
    * unreachable, timeout, 401/403, 5xx → not ok, no completion attempt.

    Never raises.
    """
    import urllib.error
    import urllib.request

    tmo = PROBE_TIMEOUT_SECONDS if timeout is None else float(timeout)
    base = (endpoint.base_url or "").rstrip("/")
    if not base:
        return ProbeResult(False, "no base_url")
    headers = {k: v for k, v in endpoint.headers().items() if k != "Content-Type"}
    try:
        req = urllib.request.Request(f"{base}/models", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=tmo) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 405, 501):
            return _completion_probe(endpoint, tmo)
        if exc.code in (401, 403):
            return ProbeResult(False, f"HTTP {exc.code}: unauthorized")
        return ProbeResult(False, f"HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return ProbeResult(False, f"unreachable: {exc}")

    try:
        data = json.loads(body)
        ids = [
            str(d.get("id"))
            for d in (data.get("data") or [])
            if isinstance(d, dict) and d.get("id")
        ]
    except Exception:
        ids = []
    if not ids:
        return _completion_probe(endpoint, tmo)
    if not _model_matches(endpoint.model, ids):
        shown = ", ".join(ids[:5]) + ("…" if len(ids) > 5 else "")
        return ProbeResult(False, f"model {endpoint.model!r} not served (has: {shown})")
    if _is_sleeping(base, headers, tmo):
        return ProbeResult(False, "asleep")
    return ProbeResult(True, "model listed")


def _is_sleeping(base: str, headers: dict, timeout: float) -> bool:
    """vLLM put to sleep (its GPU lent to another job) still lists its models
    while every completion hangs. Servers without the route are awake."""
    import urllib.request

    try:
        req = urllib.request.Request(
            f"{base.removesuffix('/v1')}/is_sleeping", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return False
    return isinstance(data, dict) and data.get("is_sleeping") is True


def _completion_probe(endpoint: Endpoint, timeout: float) -> ProbeResult:
    try:
        reply = chat_completion(
            [{"role": "user", "content": "Reply with the single word: ok"}],
            base_url=endpoint.base_url, api_key=endpoint.api_key or None,
            model=endpoint.model, timeout=timeout, retries=0,
            _resolve_key=False,
        )
    except Exception as exc:
        return ProbeResult(False, f"completion probe failed: {exc}")
    return ProbeResult(bool(reply), "completion answered")


# ── Prompt ────────────────────────────────────────────────────────────────

_SYSTEM = (
    "You extract durable knowledge from one past conversation for a personal "
    "work memory system. The user may be in ANY profession — a lawyer, doctor, "
    "accountant, chef, journalist, engineer, marketer, researcher — so judge "
    "relevance by whether it is substantive to THEIR work, not by topic. Keep "
    "ONLY things they would still need months later: concrete decisions made, "
    "hard facts established, and lessons learned. Ignore only casual small "
    "talk, jokes, and one-off trivia unrelated to their work (a recipe is "
    "noise for an engineer but real for a chef; politics is noise for most but "
    "real for a policy analyst — use judgement). Be terse: each item is one "
    "self-contained sentence with the WHY when it matters. If the conversation "
    "holds nothing durable, return empty arrays.\n\n"
    "Respond ONLY with a single JSON object, no prose, no markdown fences:\n"
    '{"project": "<project, client, case, or topic name, or null>", '
    '"decisions": ["..."], "facts": ["..."], "lessons": ["..."]}'
)


def build_messages(conv: "Conversation", known_projects: list[str] | None = None) -> list[dict]:
    """The chat messages for one conversation."""
    lines: list[str] = []
    title = (conv.title or "").strip()
    if title:
        lines.append(f"# {title}")
    for turn in (conv.turns or [])[:_MAX_TURNS]:
        text = (turn.text or "").strip()
        if not text:
            continue
        who = "User" if turn.role == "user" else "Assistant"
        lines.append(f"{who}: {text}")
    body = "\n".join(lines)
    if len(body) > _MAX_PROMPT_CHARS:
        body = body[:_MAX_PROMPT_CHARS] + "\n…[truncated]"

    hint = ""
    if known_projects:
        hint = (
            "\n\nKnown projects/clients (use one of these for \"project\" if it "
            "clearly matches, else null): " + ", ".join(known_projects[:40])
        )

    user = (
        "Extract durable knowledge from this conversation.\n\n"
        f"{body}{hint}"
    )
    return [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": user},
    ]


# ── Response parsing (thinking-model tolerant) ─────────────────────────────


def extract_json(text: str) -> dict | None:
    """The last complete top-level ``{...}`` object parseable as JSON.

    Thinking models emit reasoning before the answer, and sometimes wrap the
    JSON in ``` fences or trailing commentary. We first try the whole string,
    then walk brace-balanced candidate spans from the end and return the last
    one that parses to a dict — that is the model's final answer.
    """
    if not text:
        return None
    text = text.strip()

    # Fast path: the whole reply is JSON.
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except (json.JSONDecodeError, ValueError):
        pass

    # Collect every balanced {...} span, then try them last-first.
    spans: list[str] = []
    depth = 0
    start = -1
    in_str = False
    escape = False
    for i, ch in enumerate(text):
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start >= 0:
                    spans.append(text[start : i + 1])
                    start = -1

    for span in reversed(spans):
        try:
            obj = json.loads(span)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _coerce(raw: dict) -> Extraction:
    """Normalise a parsed dict into an :class:`Extraction` (tolerant of shape)."""

    def _strings(value) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            value = [value]
        out: list[str] = []
        for item in value if isinstance(value, list) else []:
            s = (str(item) if not isinstance(item, str) else item).strip()
            if s and s.lower() not in ("none", "n/a", "null"):
                out.append(s)
        return out

    project = raw.get("project")
    if isinstance(project, str):
        project = project.strip() or None
        if project and project.lower() in ("none", "null", "n/a"):
            project = None
    else:
        project = None

    return Extraction(
        project=project,
        decisions=_strings(raw.get("decisions")),
        facts=_strings(raw.get("facts")),
        lessons=_strings(raw.get("lessons")),
    )


# ── Endpoint call ──────────────────────────────────────────────────────────


def chat_completion(
    messages: list[dict],
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    timeout: float | None = None,
    retries: int = 2,
    _resolve_key: bool = True,
    think: bool = True,
) -> str:
    """POST to an OpenAI-compatible ``/chat/completions`` and return the reply
    text. Raises :class:`LLMError` after exhausting retries. Uses stdlib
    ``urllib`` — no extra dependency.

    The key is ``api_key`` if given, else :func:`resolve_api_key` for *this*
    ``base_url`` (so the local oMLX key never travels to a remote host).
    ``_resolve_key=False`` sends exactly ``api_key`` (an :class:`Endpoint`
    already resolved its own key; an empty one means "no key").
    ``think=False`` asks a reasoning model to answer directly (vLLM / oMLX
    ``chat_template_kwargs``); a server that rejects the field gets the plain
    request."""
    import urllib.error
    import urllib.request

    from memee.config import settings

    base = (base_url or settings.llm_base_url).rstrip("/")
    url = f"{base}/chat/completions"
    key = resolve_api_key(api_key, base) if _resolve_key else (api_key or "")
    mdl = model or settings.llm_model
    tmo = timeout if timeout is not None else settings.llm_timeout

    body_out = {
        "model": mdl,
        "messages": messages,
        "temperature": 0.1,
        "stream": False,
    }
    if not think:
        body_out["chat_template_kwargs"] = {"enable_thinking": False}
    payload = json.dumps(body_out).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"

    last_exc: Exception | None = None
    for attempt in range(max(1, retries + 1)):
        try:
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=tmo) as resp:
                body = resp.read().decode("utf-8", errors="replace")
            data = json.loads(body)
            choices = data.get("choices") or []
            if not choices:
                raise LLMError("no choices in LLM response")
            msg = choices[0].get("message") or {}
            content = msg.get("content")
            if not isinstance(content, str) or not content.strip():
                raise LLMError("empty content in LLM response")
            return content
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, LLMError) as exc:
            last_exc = exc
            if getattr(exc, "code", None) in (400, 422) and body_out.pop(
                "chat_template_kwargs", None
            ):
                payload = json.dumps(body_out).encode("utf-8")
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
            continue
    raise LLMError(f"LLM endpoint {url} failed: {last_exc}")


# ── Public entry point (monkeypatched in tests) ────────────────────────────


def extract(
    conv: "Conversation",
    *,
    known_projects: list[str] | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    timeout: float | None = None,
) -> Extraction | None:
    """Extract condensed knowledge from one conversation, or ``None`` on any
    failure (unreachable endpoint, timeout, unparseable reply). Never raises —
    the import must survive a bad conversation."""
    try:
        messages = build_messages(conv, known_projects=known_projects)
        reply = chat_completion(
            messages,
            base_url=base_url, api_key=api_key, model=model, timeout=timeout,
        )
    except LLMError as exc:
        logger.warning("LLM extract: endpoint failure on %s (%s)", getattr(conv, "id", "?"), exc)
        return None
    except Exception as exc:  # pragma: no cover — defensive
        logger.warning("LLM extract: unexpected failure on %s (%s)", getattr(conv, "id", "?"), exc)
        return None

    raw = extract_json(reply)
    if raw is None:
        logger.warning(
            "LLM extract: no JSON object in reply for %s (skipping)",
            getattr(conv, "id", "?"),
        )
        return None
    return _coerce(raw)


# ── Cluster judge: importance + human, domain-agnostic naming ──────────────
#
# The embedding clusterer (``import_cluster``) says WHICH conversations belong
# together and how big the group is — pure geometry, no reading. That is enough
# to rank importance by size, but it cannot tell a coherent recurring *matter*
# (a legal case, a patient's follow-ups, a client account, a tax filing) from a
# pile of unrelated fragments that merely embedded near each other, and its
# fallback label is a bag of frequent words ("revenue quarterly"), not a name a
# human would recognise.
#
# ``judge_cluster`` closes that gap with ONE LLM call per cluster. It is
# deliberately domain-agnostic: the prompt never mentions marketing or code, so
# a lawyer, a doctor and an accountant all get sensible verdicts. Like
# :func:`extract` it never raises — any failure returns ``None`` and the caller
# falls back to the deterministic size + junk-label heuristics.

_MAX_JUDGE_MEMBERS = 30

_JUDGE_SYSTEM = (
    "You triage clusters of past conversations for a personal work-memory "
    "system used by people in ANY field — lawyers, doctors, accountants, "
    "engineers, marketers, founders, researchers. You are given the titles and "
    "short summaries of several conversations that were grouped together "
    "because they are similar. Decide three things:\n"
    "1. is_important: is this a COHERENT, recurring theme worth remembering "
    "months later — a real project, case, client, patient, matter, account or "
    "ongoing subject — as opposed to incidental noise (one-off questions, "
    "chit-chat, jokes, or unrelated fragments that only happen to look alike)?\n"
    "2. name: a short, human, domain-appropriate name a colleague would "
    "recognise. Examples across fields: \"Case: Novák v. Stát\", "
    "\"Patient XY — diabetes follow-up\", \"Contoso Brand\", \"Q3 VAT filing\", "
    "\"Kitchen renovation\". Name what the group is actually about; do not "
    "invent facts.\n"
    "3. kind: \"project\" (a bounded body of work / case / client / matter), "
    "\"topic\" (an ongoing subject of interest) or \"noise\" (not worth "
    "keeping).\n\n"
    "Respond ONLY with a single JSON object, no prose, no markdown fences:\n"
    '{"is_important": true, "name": "<name>", "kind": "project|topic|noise"}'
)


@dataclass
class ClusterVerdict:
    """The LLM's verdict on one cluster: keep?, what to call it, what it is."""

    is_important: bool
    name: str
    kind: str  # "project" | "topic" | "noise"


def build_judge_messages(
    members: list[tuple[str, str]], *, hint_label: str | None = None
) -> list[dict]:
    """Chat messages asking the model to judge one cluster (title/summary pairs)."""
    lines: list[str] = []
    for i, (title, summary) in enumerate(members[:_MAX_JUDGE_MEMBERS], start=1):
        t = (title or "").strip()
        s = (summary or "").strip()
        entry = f"{i}. {t}" if t else f"{i}. (untitled)"
        if s:
            entry += f" — {s[:200]}"
        lines.append(entry)
    body = "\n".join(lines)
    if len(body) > _MAX_PROMPT_CHARS:
        body = body[:_MAX_PROMPT_CHARS] + "\n…[truncated]"

    hint = ""
    if hint_label and hint_label.strip():
        hint = (
            f'\n\nA rough auto-generated label for this group is '
            f'"{hint_label.strip()}"; improve on it if you can.'
        )

    user = (
        "Here is a group of past conversations that were clustered together "
        "because they are similar. Judge whether they form a coherent, "
        "important recurring theme worth remembering, name it, and classify "
        f"it.\n\n{body}{hint}"
    )
    return [
        {"role": "system", "content": _JUDGE_SYSTEM},
        {"role": "user", "content": user},
    ]


def _coerce_verdict(raw: dict, *, fallback_name: str = "") -> ClusterVerdict:
    """Normalise a parsed dict into a :class:`ClusterVerdict` (tolerant of shape)."""
    imp = raw.get("is_important")
    if isinstance(imp, bool):
        important = imp
    elif isinstance(imp, (int, float)):
        important = bool(imp)
    elif isinstance(imp, str):
        important = imp.strip().lower() in ("true", "yes", "1", "y", "important")
    else:
        important = False

    name = raw.get("name")
    name = name.strip() if isinstance(name, str) else ""
    if not name or name.lower() in ("none", "null", "n/a", "topic", "unknown"):
        name = (fallback_name or "").strip()

    kind = raw.get("kind")
    kind = kind.strip().lower() if isinstance(kind, str) else ""
    if kind not in ("project", "topic", "noise"):
        kind = "topic" if important else "noise"
    if kind == "noise":
        important = False

    return ClusterVerdict(is_important=important, name=name or "topic", kind=kind)


def judge_cluster(
    members: list[tuple[str, str]],
    *,
    hint_label: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    timeout: float | None = None,
) -> ClusterVerdict | None:
    """Judge a cluster's importance and give it a human, domain-agnostic name.

    ``members`` is ``[(title, summary), …]`` for the cluster's conversations.
    Returns a :class:`ClusterVerdict`, or ``None`` on ANY failure (endpoint
    down, timeout, unparseable reply) so the caller falls back to the
    deterministic size + junk-label heuristics — the import never depends on a
    model being up. This is the single monkeypatch seam for tests.
    """
    if not members:
        return None
    try:
        messages = build_judge_messages(members, hint_label=hint_label)
        reply = chat_completion(
            messages,
            base_url=base_url, api_key=api_key, model=model, timeout=timeout,
        )
    except LLMError as exc:
        logger.warning("judge_cluster: endpoint failure (%s)", exc)
        return None
    except Exception as exc:  # pragma: no cover — defensive
        logger.warning("judge_cluster: unexpected failure (%s)", exc)
        return None

    raw = extract_json(reply)
    if raw is None:
        logger.warning("judge_cluster: no JSON object in reply (falling back)")
        return None
    return _coerce_verdict(raw, fallback_name=(hint_label or ""))


def health_check(
    *,
    base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    timeout: float | None = None,
) -> bool:
    """Cheap liveness probe — :func:`probe_endpoint` on one endpoint.

    ``GET /models`` (model must be listed) with a short timeout and the key
    that belongs to ``base_url``; a trivial completion only when the server
    has no usable ``/models``.
    """
    from memee.config import settings

    try:
        base = base_url or settings.llm_base_url
        ep = Endpoint(
            base_url=base,
            model=model or settings.llm_model,
            api_key=resolve_api_key(api_key, base),
        )
        return probe_endpoint(ep, timeout=timeout).ok
    except Exception:
        return False
