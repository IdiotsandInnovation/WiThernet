"""Tiny JSON-lines protocol over a Unix socket between daemon and clients."""

from __future__ import annotations

import json
import socket
import struct

from .config import SOCKET_PATH


class DaemonUnavailable(ConnectionError):
    pass


class RequestFailed(RuntimeError):
    def __init__(self, message: str, code: str = "error") -> None:
        super().__init__(message)
        self.code = code


def request(cmd: str, timeout: float = 5.0, path: str = SOCKET_PATH, **kwargs) -> dict:
    payload = json.dumps({"cmd": cmd, **kwargs}).encode() + b"\n"
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(path)
    except OSError as exc:
        raise DaemonUnavailable(f"WiThernet daemon is not running ({exc.strerror})") from exc
    with sock:
        sock.sendall(payload)
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
    try:
        reply = json.loads(buf)
    except json.JSONDecodeError as exc:
        raise RequestFailed("malformed reply from daemon") from exc
    if not reply.get("ok"):
        raise RequestFailed(reply.get("error", "unknown error"), reply.get("code", "error"))
    return reply.get("result", {})


def peer_credentials(conn: socket.socket) -> tuple[int, int, int]:
    """(pid, uid, gid) of the process on the other end of a Unix socket."""
    data = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", data)
