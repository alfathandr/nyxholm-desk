"""The real supervisor, for tests with a fake Exness on this computer.

In production every Exness connection goes through the gateway, which only opens tunnels to Exness
itself. The stand-in lives on 127.0.0.1, so here the engines connect to it directly.
"""

from __future__ import annotations

import sys

from app.supervisor import Spec, Supervisor, main


class DirectSupervisor(Supervisor):
    def environment(self, spec: Spec) -> dict[str, str]:
        env = super().environment(spec)
        del env["HTTPS_PROXY"]
        return env


if __name__ == "__main__":
    sys.exit(main(DirectSupervisor))
