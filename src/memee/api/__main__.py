"""``python -m memee.api`` — run the REST API without the CLI.

Equivalent to ``memee api``, and useful where the console script is not
on PATH (a container entrypoint, a systemd unit, a bare venv).
"""

from __future__ import annotations

import argparse
import sys

from memee.api.server import DEFAULT_HOST, DEFAULT_PORT, ApiConfigError, run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m memee.api",
        description="Serve the Memee REST API (GET read surface + token-gated writes).",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"default: {DEFAULT_HOST}")
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help=f"default: {DEFAULT_PORT}"
    )
    parser.add_argument("--reload", action="store_true", help="auto-reload on edits")
    parser.add_argument("--log-level", default="info")
    parser.add_argument(
        "--allow-insecure",
        action="store_true",
        help="bind off-loopback without MEMEE_TOKEN (not recommended)",
    )
    args = parser.parse_args(argv)

    try:
        run(
            args.host,
            args.port,
            reload=args.reload,
            log_level=args.log_level,
            allow_insecure=args.allow_insecure,
        )
    except ApiConfigError as exc:
        print(f"memee api: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
