"""Serve a folder over DLNA from the command line, like ``python -m http.server``.

Usage::

    python -m pydlna                    # serve the current directory
    python -m pydlna 8300 -d D:/Movies  # pick a port and folder
    python -m pydlna --flat             # one big list instead of sub-folders

Sub-folders containing media show up as browsable folders on TVs and other
DLNA clients. Press Ctrl+C to stop.
"""

from __future__ import annotations

import argparse
import ipaddress
import logging
import os
import socket
import sys
import uuid
from pathlib import Path
from typing import Optional, Sequence

from pydlna.server import DLNA_Server

DEFAULT_ALLOW = "192.168.0.0/16"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pydlna",
        description="Serve a folder and its sub-folders as a DLNA media server.",
    )
    parser.add_argument("port", nargs="?", type=int, default=8200,
                        help="HTTP port to serve on (default: 8200; 0 picks a free port)")
    parser.add_argument("-d", "--directory", default=os.getcwd(),
                        help="folder to serve (default: current directory)")
    parser.add_argument("-b", "--bind", default="0.0.0.0", metavar="ADDRESS",
                        help="address to bind to (default: all interfaces)")
    parser.add_argument("-n", "--name", default=None,
                        help="name shown on renderers (default: 'PyDLNA: <folder> on <host>')")
    parser.add_argument("--flat", action="store_true",
                        help="list every file in one container instead of mirroring sub-folders")
    parser.add_argument("--no-recursive", action="store_true",
                        help="only serve files directly inside the folder")
    parser.add_argument("--allow", action="append", metavar="CIDR",
                        help="client network allowed to browse/stream; repeatable "
                             "(default: 192.168.0.0/16; this machine is always allowed)")
    parser.add_argument("--allow-any", action="store_true",
                        help="allow clients from any address")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="log every HTTP and SOAP request")
    return parser


def stable_udn(directory: Path, port: int) -> str:
    """A UDN that stays the same across restarts, so renderers don't collect stale duplicates."""
    key = f"pydlna:{socket.gethostname()}:{directory}:{port}"
    return f"uuid:{uuid.uuid5(uuid.NAMESPACE_URL, key)}"


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    directory = Path(args.directory).expanduser().resolve()
    if not directory.is_dir():
        print(f"error: {directory} is not a directory", file=sys.stderr)
        return 2

    allowed = None if args.allow_any else (args.allow or [DEFAULT_ALLOW])
    try:
        allowed_networks = None if allowed is None else [
            ipaddress.ip_network(n, strict=False) for n in allowed
        ]
    except ValueError as exc:
        print(f"error: --allow: {exc}", file=sys.stderr)
        return 2

    name = args.name or f"PyDLNA: {directory.name or directory} on {socket.gethostname()}"
    server = DLNA_Server(name=name, host=args.bind, port=args.port,
                         udn=stable_udn(directory, args.port), allowed_networks=allowed)
    if allowed_networks is not None and not server.is_allowed(server.local_ip):
        print(f"warning: this machine's LAN address {server.local_ip} is outside "
              f"{', '.join(allowed)}; renderers may not be able to reach it", file=sys.stderr)
    count = server.library.add_directory(
        directory, recursive=not args.no_recursive, folders=not args.flat
    )
    folders = len(server.library.folders)
    print(f"Found {count} media file(s) in {folders} sub-folder(s) under {directory}")
    if count == 0:
        print("warning: nothing to serve yet (only audio, video and image files are listed)",
              file=sys.stderr)

    try:
        server.start()
    except OSError as exc:
        print(f"error: could not listen on {args.bind}:{args.port}: {exc}", file=sys.stderr)
        return 1
    print(f"Serving '{name}' over DLNA at {server.base_url}/device.xml (Ctrl+C to stop)")
    print("Allowed clients: " + ("any" if allowed is None else ", ".join(allowed) + " (+ this machine)"))
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
