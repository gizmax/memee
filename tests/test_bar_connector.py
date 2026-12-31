"""Menubar connector surface (v2.4.19).

Pure-function tests only — building the real rumps ``App`` needs a
WindowServer, so (like the rest of the bar suite) these exercise the
label/QR/clipboard/status helpers directly.
"""

from __future__ import annotations

from memee.bar import app as bar_app


# ── connector_status_line ──────────────────────────────────────────────────


def test_line_off_when_not_installed():
    line = bar_app.connector_status_line({"supported": True, "installed": False})
    assert line == "Connector: ○ off"


def test_line_live_shows_url():
    line = bar_app.connector_status_line({
        "supported": True, "installed": True, "loaded": True, "funnel": True,
        "url": "https://host.ts.net/mcp",
    })
    assert line.startswith("Connector: ●")
    assert "https://host.ts.net/mcp" in line


def test_line_starting_when_loaded_but_no_funnel():
    line = bar_app.connector_status_line({
        "supported": True, "installed": True, "loaded": True, "funnel": False,
        "url": "https://host.ts.net/mcp",
    })
    assert "◐" in line and "starting" in line


def test_line_unsupported():
    assert "macOS only" in bar_app.connector_status_line({"supported": False})
    assert "macOS only" in bar_app.connector_status_line({})


# ── render_qr_text ─────────────────────────────────────────────────────────


def test_qr_text_contains_url_even_without_qrcode(monkeypatch):
    # Whether or not qrcode is installed, the URL must be in the output so
    # the fallback is always usable.
    out = bar_app.render_qr_text("https://host.ts.net/mcp")
    assert "https://host.ts.net/mcp" in out


def test_qr_text_empty_url_is_empty():
    assert bar_app.render_qr_text("") == ""


# ── bar_status_lines (the `memee bar status` logic) ────────────────────────


def test_status_lines_include_connector(monkeypatch):
    monkeypatch.setattr(
        bar_app, "_read_connector_status",
        lambda: {"supported": True, "installed": True, "loaded": True,
                 "funnel": True, "url": "https://host.ts.net/mcp"},
    )
    monkeypatch.setattr(bar_app, "read_state", lambda: {})
    lines = bar_app.bar_status_lines()
    joined = "\n".join(lines)
    assert "Memee menubar status" in joined
    assert "Connector: ●" in joined
    assert "https://host.ts.net/mcp" in joined


def test_status_lines_survive_connector_failure(monkeypatch):
    """A raising ``connector_status`` is swallowed by the fenced wrapper, so
    the menubar status still renders (with an off/unknown connector line)."""
    from memee import connector

    def boom():
        raise RuntimeError("launchctl exploded")

    monkeypatch.setattr(connector, "connector_status", boom)
    monkeypatch.setattr(bar_app, "read_state", lambda: {})
    lines = bar_app.bar_status_lines()
    assert any("Connector:" in ln for ln in lines)
