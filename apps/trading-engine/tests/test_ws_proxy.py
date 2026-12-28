"""The ticks socket has to get through the gateway's egress proxy with the engine's token."""

from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace
from urllib.parse import quote

import websockets

from app.exness.client import ExnessWsClient

# The shape of a per account engine token of the gateway (engines.AccountToken).
TOKEN = "7c1d0b8e-user:3c55c456-account.0f3a9b"  # noqa: S105 (contoh, bukan rahasia)


async def test_the_proxy_receives_the_token_as_the_gateway_knows_it() -> None:
    seen: list[str] = []

    async def proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        for line in head.split("\r\n"):
            name, _, value = line.partition(": ")
            if name.lower() == "proxy-authorization":
                seen.append(base64.b64decode(value.split()[1]).decode())
        writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()

    async with await asyncio.start_server(proxy, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        # Built the way the supervisor builds HTTPS_PROXY.
        url = f"http://engine:{quote(TOKEN, safe='')}@127.0.0.1:{port}"
        rest = SimpleNamespace(api_key="k", private_key=None, proxy_url=url)
        client = ExnessWsClient(rest_client=rest)  # type: ignore[arg-type]
        client._signed_ws_headers = lambda _path: {}  # type: ignore[method-assign]  # noqa: SLF001
        try:
            options = client._connect_kwargs("/ws")  # noqa: SLF001
            async with websockets.connect("wss://exness.invalid/ws", **options):
                pass
        except websockets.exceptions.InvalidHandshake:
            pass
    assert seen == [f"engine:{TOKEN}"]
