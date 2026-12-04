"""Client for the control socket of a running module (pyobs-core >= 2.37).

One JSON object per line as request (``{"command": "status"}``), one as reply, then the connection is closed. The
protocol and the socket path are those of pyobs-core's ``pyobs.utils.control``, which web-admin doesn't depend on.
See specs/plans/2026-12-04-module-control-socket.md.
"""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

SOCKET_SUFFIX = ".sock"

# longest reply
_MAX_REPLY = 16 * 1024 * 1024


def request(path: Path, command: str, timeout: float = 1.0, **options: Any) -> dict[str, Any]:
    """Sends a command to the module behind a control socket and returns its reply.

    Raises:
        OSError: If there is no such socket, nobody listens, or access is denied. TimeoutError if there is no answer.
        ValueError: If the reply is invalid.
    """
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path))
        sock.sendall(json.dumps({"command": command, **options}).encode() + b"\n")
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
            if len(data) > _MAX_REPLY:
                raise ValueError("Reply too long.")
    reply = json.loads(data)
    if not isinstance(reply, dict):
        raise ValueError("Reply must be a JSON object.")
    return reply
