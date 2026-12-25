"""Engine nyata untuk uji MCP end to end dari Gateway (dipanggil oleh tes Go, bukan pytest).

Menjalankan ``create_app`` dengan runtime demo (tanpa koneksi Exness) di ``127.0.0.1`` port
acak, lalu mencetak ``PORT <n>`` ke stdout. Kredensial Exness dan Hermes adalah nilai palsu dari
environment (``NYX_E2E_EXNESS_KEY``, ``NYX_E2E_EXNESS_SECRET``, ``NYX_E2E_HERMES_KEY``) agar tes
bisa memeriksa bahwa nilai itu tidak pernah keluar lewat MCP maupun log. Tidak ada order dan
tidak ada panggilan ke Exness: ``auto_connect_exness=False``.

Pemakaian: ``python tests/mcp_e2e_engine.py <data_dir>`` dari direktori ``apps/trading-engine``.
"""

from __future__ import annotations

import logging
import os
import socket
import sys
from pathlib import Path

import uvicorn

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402


def main() -> int:
    data_dir = Path(sys.argv[1] if len(sys.argv) > 1 else ".e2e-engine")
    data_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        env="test",
        log_level="info",
        http_host="127.0.0.1",
        http_port=0,
        data_dir=data_dir,
        instrument="XAUUSD",
        exness_discovery_base_url="",
        exness_api_key=os.environ.get("NYX_E2E_EXNESS_KEY", ""),
        exness_api_secret=os.environ.get("NYX_E2E_EXNESS_SECRET", ""),
        exness_account_id="",
        egress_proxy_url="",
        hermes_base_url="",
        hermes_api_key=os.environ.get("NYX_E2E_HERMES_KEY", ""),
        hermes_model="hermes-agent",
        gateway_ai_bridge_url="",
    )
    app = create_app(settings, auto_connect_exness=False)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    print(f"PORT {port}", flush=True)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    config = uvicorn.Config(app, log_level="info", access_log=True, lifespan="on")
    uvicorn.Server(config).run(sockets=[sock])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
