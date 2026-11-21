"""siblings-relay: forwards the host gateway's sibling ports to the host's loopback.

rodalies-pulse, legacy-to-ai and pregunta-dades publish their ports on the host's 127.0.0.1 only,
so a container that dials ``host.docker.internal`` (``host-gateway``, the docker0 address) finds
nothing there. This process runs on the host network (``compose.siblings.yaml``), listens on that
gateway address only, never on every interface, and pipes each connection to ``127.0.0.1`` on the
same port. It reads nothing it forwards.
"""

import asyncio
import functools
import ipaddress
import logging
import os
import socket
from collections.abc import Mapping
from typing import Final

__all__ = ["main", "routes_from_env", "serve"]

PORTS_ENV: Final = "MESH_RELAY_PORTS"
HOST_ENV: Final = "MESH_RELAY_HOST"
DEFAULT_PORTS: Final = "18081,18084,18085"  # legacy-to-ai, pregunta-dades, rodalies-pulse
_CHUNK: Final = 64 * 1024
_LOG = logging.getLogger("a2a_mesh.relay")


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while chunk := await reader.read(_CHUNK):
            writer.write(chunk)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()  # a half-close passes through; the other direction keeps flowing
    except OSError:
        pass


async def _forward(
    target: tuple[str, int], reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    try:
        upstream_reader, upstream_writer = await asyncio.open_connection(*target)
    except OSError:
        writer.close()  # the sibling is down: the client sees a closed connection
        return
    try:
        await asyncio.gather(_pipe(reader, upstream_writer), _pipe(upstream_reader, writer))
    finally:
        writer.close()
        upstream_writer.close()


async def serve(listen: str, routes: Mapping[int, tuple[str, int]]) -> list[asyncio.Server]:
    """One listener per ``listen:port``, each piped to its ``(host, port)`` target."""
    return [
        await asyncio.start_server(functools.partial(_forward, target), listen, port)
        for port, target in routes.items()
    ]


def routes_from_env(env: Mapping[str, str]) -> tuple[str, dict[int, tuple[str, int]]]:
    """The gateway address to listen on and ``{port: ("127.0.0.1", port)}``."""
    address = socket.gethostbyname(env.get(HOST_ENV) or "host.docker.internal")
    ip = ipaddress.ip_address(address)
    if ip.is_unspecified or ip.is_loopback:
        raise ValueError(f"refusing to relay on {address}: only the host-gateway address")
    ports = [int(port) for port in (env.get(PORTS_ENV) or DEFAULT_PORTS).split(",") if port.strip()]
    if not ports or any(not 1024 <= port <= 65535 for port in ports):
        raise ValueError(f"{PORTS_ENV} must list unprivileged ports")
    return address, {port: ("127.0.0.1", port) for port in ports}


async def _run() -> None:  # pragma: no cover - process entry point, exercised by compose
    listen, routes = routes_from_env(os.environ)
    servers = await serve(listen, routes)
    _LOG.info("relaying %s:%s to 127.0.0.1", listen, ",".join(map(str, routes)))
    await asyncio.gather(*(server.serve_forever() for server in servers))


def main() -> None:  # pragma: no cover - process entry point, exercised by compose
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(_run())


if __name__ == "__main__":  # pragma: no cover
    main()
