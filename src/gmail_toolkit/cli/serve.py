"""Serve the read-only local viewer (localhost only)."""

from __future__ import annotations

import socket
from pathlib import Path

import typer

from ..viewer import create_app
from .validators import port_callback


def _pick_port(preferred: int) -> int:
    """An open port: *preferred* when it is free, else an OS-chosen one.

    Binds a throwaway socket to test the port, so the check is the
    bind itself rather than a scan (a scan can lie between the check
    and the real bind). There is a small window between closing the
    probe and the server binding, but on a local machine that only
    means the server reports the conflict instead of starting.
    ``preferred`` 0 means "any free port" outright.
    """
    if preferred == 0:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            return probe.getsockname()[1]
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            pass
    # Preferred is taken; let the OS pick a free ephemeral port.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def serve(
    exports_dir: Path = typer.Option(
        Path("exports"), "--exports-dir", help="Root directory for exports."
    ),
    port: int = typer.Option(
        5000,
        "--port",
        callback=port_callback,
        help="Local port to listen on (localhost only); 0 picks a free port.",
    ),
) -> None:
    """Start the read-only viewer at http://127.0.0.1:<port>.

    There is deliberately no ``--host`` flag: the viewer serves real
    mailbox content, so it must never be exposed beyond this machine.
    The requested port is used when it is free; when it is already in
    use, a free port is picked instead of failing to start.
    """
    app = create_app(exports_dir)
    chosen = _pick_port(port)
    if chosen != port:
        typer.echo(f"Port {port} is in use; using port {chosen} instead.")
    typer.echo(f"Viewer: http://127.0.0.1:{chosen} (read-only, localhost only)")
    typer.echo("Press Ctrl+C to stop.")
    app.run(host="127.0.0.1", port=chosen, debug=False, use_reloader=False)
