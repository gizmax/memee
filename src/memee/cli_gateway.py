"""``memee gateway``: memory for any client of a local model server."""

from __future__ import annotations

import json

import click


@click.group("gateway")
def gateway():
    """OpenAI-compatible endpoint that adds memory to local models."""


@gateway.command("run")
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=7880, show_default=True, type=int)
@click.option("--upstream", "-u", multiple=True, metavar="NAME=URL",
              help="Model server; repeatable. Default: ~/.memee/gateway.json.")
def run_cmd(host, port, upstream):
    """Serve. Point the client's base URL here instead of the model server."""
    from memee import gateway as gw
    from memee.serve_http import _port_in_use

    try:
        upstreams = gw.load_upstreams(upstream)
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    if not upstreams:
        raise click.ClickException(
            "no model server: use --upstream NAME=URL or `memee gateway add`."
        )
    if _port_in_use(host, port):
        raise click.ClickException(f"port {port} on {host} is already in use")
    names = ", ".join(f"{u.name} ({u.base_url})" for u in upstreams)
    click.echo(f"memee gateway http://{host}:{port}/v1 -> {names}", err=True)
    gw.run(host, port, upstreams)


@gateway.command("add")
@click.argument("name")
@click.argument("url")
@click.option("--key-stdin", is_flag=True, help="Read the server's API key from stdin.")
def add_cmd(name, url, key_stdin):
    """Remember a model server in ~/.memee/gateway.json."""
    from memee import gateway as gw
    from memee.hook_endpoint import _write_private

    try:
        entry = {"name": name, "base_url": gw.normalize_base_url(url)}
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if key_stdin:
        entry["api_key"] = click.get_text_stream("stdin").readline().strip()
    path = gw.config_path()
    data = json.loads(path.read_text("utf-8")) if path.is_file() else {}
    rest = [u for u in data.get("upstreams") or [] if u.get("name") != name]
    data["upstreams"] = [*rest, entry]
    _write_private(path, json.dumps(data, indent=2) + "\n")
    click.echo(f"{name}: {entry['base_url']}")


@gateway.command("key")
def key_cmd():
    """Print the key clients must send."""
    from memee import gateway as gw

    click.echo(gw.ensure_token())
