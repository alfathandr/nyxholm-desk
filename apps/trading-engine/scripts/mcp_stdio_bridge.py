#!/usr/bin/env python3
"""Stdio to Streamable HTTP bridge for the Nyxholm Trading MCP server.

Untuk klien MCP yang hanya mendukung server lokal lewat stdio (mis. Claude Desktop).
Skrip membaca pesan JSON-RPC per baris dari stdin, mengirimnya dengan POST ke URL MCP
dengan header ``Authorization: Bearer <token>``, menyimpan ``Mcp-Session-Id`` dari respons
``initialize`` dan menulis setiap respons sebagai satu baris JSON ke stdout. Log ke stderr.

Konfigurasi lewat environment:

* ``NYX_MCP_URL``   URL publik, mis. ``https://<domain>/mcp/trading`` (wajib)
* ``NYX_MCP_TOKEN`` token ``nyx_mcp_...`` (wajib)
* ``NYX_MCP_TIMEOUT`` detik per request (opsional, default 60)

Contoh ``claude_desktop_config.json``::

    {
      "mcpServers": {
        "nyxholm-trading": {
          "command": "python3",
          "args": ["/path/ke/mcp_stdio_bridge.py"],
          "env": {
            "NYX_MCP_URL": "https://<domain>/mcp/trading",
            "NYX_MCP_TOKEN": "nyx_mcp_..."
          }
        }
      }
    }

Hanya memakai pustaka standar Python 3.10+. Saat stdin ditutup, sesi diakhiri dengan DELETE.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any

PROTOCOL_FALLBACK = "2025-06-18"
HTTP_ERRORS = {
    401: "Token MCP tidak valid atau sudah dicabut (HTTP 401). Buat token baru di aplikasi.",
    403: "Token MCP tidak punya akses (HTTP 403).",
    429: "Batas laju MCP terlampaui (HTTP 429). Coba lagi setelah satu menit.",
    503: "Server MCP belum siap (HTTP 503). Coba lagi sebentar lagi.",
}


def _is_rpc(reply: Any) -> bool:
    if isinstance(reply, list):
        return any(_is_rpc(r) for r in reply)
    return isinstance(reply, dict) and reply.get("jsonrpc") == "2.0"


class Bridge:
    def __init__(self, url: str, token: str, timeout: float = 60.0) -> None:
        if not url.lower().startswith(("https://", "http://")):
            raise ValueError("NYX_MCP_URL harus berupa URL http(s)")
        self.url = url
        self.token = token
        self.timeout = timeout
        self.session_id: str | None = None
        self.protocol_version: str | None = None

    def _headers(self) -> dict[str, str]:
        h = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            h["MCP-Protocol-Version"] = self.protocol_version
        return h

    def _open(self, method: str, data: bytes | None) -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(  # noqa: S310 - scheme validated in __init__
            self.url, data=data, method=method, headers=self._headers()
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310
                return resp.status, dict(resp.headers.items()), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers.items()), exc.read()

    @staticmethod
    def _parse_body(headers: dict[str, str], raw: bytes) -> list[Any]:
        ctype = next((v for k, v in headers.items() if k.lower() == "content-type"), "")
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return []
        if "text/event-stream" in ctype:
            out: list[Any] = []
            for line in text.splitlines():
                if line.startswith("data:"):
                    payload = line[5:].strip()
                    if payload:
                        out.append(json.loads(payload))
            return out
        return [json.loads(text)]

    def send(self, message: Any) -> list[Any]:
        """POST one JSON-RPC message (or batch); return the messages to write to stdout."""
        is_init = isinstance(message, dict) and message.get("method") == "initialize"
        if is_init:
            self.session_id = None
        status, headers, raw = self._open("POST", json.dumps(message).encode("utf-8"))
        if status == 404 and self.session_id and not is_init:
            self.session_id = None
            return self._error_for(message, -32001, "Sesi MCP kedaluwarsa; ulangi initialize")
        if status == 202:
            return []
        try:
            replies = self._parse_body(headers, raw)
        except ValueError:
            return self._error_for(message, -32603, f"Respons server bukan JSON (HTTP {status})")
        if is_init and status == 200:
            sid = next((v for k, v in headers.items() if k.lower() == "mcp-session-id"), None)
            self.session_id = sid
            for r in replies:
                if isinstance(r, dict) and isinstance(r.get("result"), dict):
                    self.protocol_version = r["result"].get("protocolVersion", PROTOCOL_FALLBACK)
        if status >= 400 and not any(isinstance(r, dict | list) and _is_rpc(r) for r in replies):
            # Gateway menjawab problem+json (401, 429, 503), bukan JSON-RPC: ubah jadi error
            # JSON-RPC agar klien stdio tidak menerima pesan yang tidak dikenal.
            text = HTTP_ERRORS.get(status, f"HTTP {status} dari server MCP")
            print(f"mcp bridge: {text}", file=sys.stderr)
            return self._error_for(message, -32001 if status in HTTP_ERRORS else -32603, text)
        flat: list[Any] = []
        for r in replies:
            flat.extend(r if isinstance(r, list) else [r])
        if isinstance(message, dict) and "id" in message:
            for r in flat:
                if isinstance(r, dict) and r.get("id") is None and "error" in r:
                    r["id"] = message["id"]
        return flat

    @staticmethod
    def _error_for(message: Any, code: int, text: str) -> list[Any]:
        items = message if isinstance(message, list) else [message]
        return [
            {"jsonrpc": "2.0", "id": m.get("id"), "error": {"code": code, "message": text}}
            for m in items
            if isinstance(m, dict) and "id" in m and "method" in m
        ]

    def close(self) -> None:
        if self.session_id:
            try:
                self._open("DELETE", None)
            except (OSError, urllib.error.URLError):
                pass
            self.session_id = None


def _write(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    url = os.environ.get("NYX_MCP_URL", "").strip()
    token = os.environ.get("NYX_MCP_TOKEN", "").strip()
    if not url or not token:
        print("NYX_MCP_URL dan NYX_MCP_TOKEN wajib diisi", file=sys.stderr)
        return 2
    try:
        timeout = float(os.environ.get("NYX_MCP_TIMEOUT", "60"))
        bridge = Bridge(url, token, timeout)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                _write(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Parse error"},
                    }
                )
                continue
            try:
                for reply in bridge.send(message):
                    _write(reply)
            except (OSError, urllib.error.URLError) as exc:
                print(f"mcp bridge: koneksi gagal: {exc}", file=sys.stderr)
                for reply in Bridge._error_for(message, -32603, "Server MCP tidak dapat dihubungi"):
                    _write(reply)
    finally:
        bridge.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
