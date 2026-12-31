"""OSS hygiene: no machine-specific hostnames or tailnet IPs in src/ or docs/.

Examples must use the placeholders ``myhost.example.ts.net`` and
``100.64.0.1`` (the first address of Tailscale's CGNAT range). A real
tailnet name (``tail<6 hex>.ts.net``) or any other ``100.64.0.0/10``
address is a leak of somebody's actual setup into the published package.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCAN_DIRS = ("src", "docs")
SUFFIXES = {".py", ".md", ".txt", ".toml", ".json", ".yaml", ".yml", ".html", ".plist", ".sh"}

# A Tailscale-generated tailnet name, e.g. ``tail1a2b3c.ts.net``.
TAILNET_NAME = re.compile(r"\btail[0-9a-f]{6}\.ts\.net\b", re.IGNORECASE)
# Tailscale CGNAT range 100.64.0.0/10 → second octet 64..127.
TAILNET_IP = re.compile(r"\b100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.\d{1,3}\.\d{1,3}\b")
ALLOWED_IPS = {"100.64.0.1"}


def _scan_files():
    for d in SCAN_DIRS:
        base = ROOT / d
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if p.is_file() and p.suffix.lower() in SUFFIXES and "__pycache__" not in p.parts:
                yield p


def _hits(text: str) -> list[str]:
    found = [m.group(0) for m in TAILNET_NAME.finditer(text)]
    found += [m.group(0) for m in TAILNET_IP.finditer(text) if m.group(0) not in ALLOWED_IPS]
    return found


def test_patterns_catch_real_looking_strings():
    assert _hits("https://box.tail1a2b3c.ts.net/mcp")
    assert _hits("ssh 100.99.1.2")
    assert not _hits("https://myhost.example.ts.net and 100.64.0.1 and 10.0.0.1")
    assert not _hits("100.200.1.1")  # outside the CGNAT range


@pytest.mark.parametrize("subdir", SCAN_DIRS)
def test_no_machine_specific_strings(subdir):
    leaks = []
    for p in _scan_files():
        if p.relative_to(ROOT).parts[0] != subdir:
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        for i, line in enumerate(text.splitlines(), 1):
            for hit in _hits(line):
                leaks.append(f"{p.relative_to(ROOT)}:{i}: {hit}")
    assert not leaks, "machine-specific strings found:\n" + "\n".join(leaks)
