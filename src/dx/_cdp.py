"""Minimal loopback-only Chrome DevTools Protocol client (stdlib only).

Used by ``dx verify-gui --journey`` to drive a local headless Chrome for
``web_cdp`` journeys without adding a browser-automation dependency to dx.
Only ``ws://127.0.0.1`` (or ``localhost``) debugging endpoints are accepted:
CDP over plaintext TCP to a remote host would hand page control to the network.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import socket
import struct
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlparse

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_FRAME_BYTES = 16 * 1024 * 1024
_MAX_HANDSHAKE_BYTES = 64 * 1024
_MAX_TARGET_LIST_BYTES = 1024 * 1024
_MAX_EVENT_FRAMES = 1000


class CdpError(RuntimeError):
    """The CDP endpoint was unreachable or returned an error."""


def _validate_ws_url(url: str) -> tuple[str, int, str]:
    parsed = urlparse(url)
    if parsed.scheme != "ws" or parsed.hostname not in _LOOPBACK_HOSTS or parsed.port is None:
        raise CdpError(f"refusing non-loopback CDP websocket URL: {url!r}")
    return parsed.hostname, parsed.port, parsed.path


def _apply_deadline(sock: socket.socket, deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CdpError("CDP operation exceeded its absolute deadline")
    sock.settimeout(remaining)


def _send_all(sock: socket.socket, data: bytes, deadline: float) -> None:
    view = memoryview(data)
    try:
        while view:
            _apply_deadline(sock, deadline)
            sent = sock.send(view)
            if sent <= 0:
                raise CdpError("CDP socket closed during send")
            view = view[sent:]
    except OSError as exc:
        raise CdpError(f"CDP send failed: {exc}") from exc


def _recv_exact(sock: socket.socket, n: int, deadline: float | None = None) -> bytes:
    if n > _MAX_FRAME_BYTES:
        raise CdpError(f"websocket frame length {n} exceeds {_MAX_FRAME_BYTES}-byte cap")
    buf = bytearray()
    try:
        while len(buf) < n:
            if deadline is not None:
                _apply_deadline(sock, deadline)
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise CdpError("websocket closed mid-frame")
            buf.extend(chunk)
    except OSError as exc:
        raise CdpError(f"CDP recv failed: {exc}") from exc
    return bytes(buf)


def encode_frame(payload: bytes, *, opcode: int = 0x1, fin: bool = True, mask: bool = True) -> bytes:
    """Encode one WebSocket frame. Client frames are masked per RFC 6455 §5.3."""
    first = (0x80 if fin else 0) | (opcode & 0x0F)
    n = len(payload)
    mask_bit = 0x80 if mask else 0
    if n < 126:
        header = struct.pack("!BB", first, mask_bit | n)
    elif n <= 0xFFFF:
        header = struct.pack("!BBH", first, mask_bit | 126, n)
    else:
        header = struct.pack("!BBQ", first, mask_bit | 127, n)
    if not mask:
        return header + payload
    key = os.urandom(4)
    masked = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    return header + key + masked


def decode_frame(sock: socket.socket, deadline: float | None = None) -> tuple[int, bool, bytes]:
    """Read one frame, returning (opcode, fin, unmasked payload)."""
    b1, b2 = _recv_exact(sock, 2, deadline)
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", _recv_exact(sock, 2, deadline))
    elif length == 127:
        (length,) = struct.unpack("!Q", _recv_exact(sock, 8, deadline))
    if length > _MAX_FRAME_BYTES:
        raise CdpError(f"websocket frame length {length} exceeds {_MAX_FRAME_BYTES}-byte cap")
    key = _recv_exact(sock, 4, deadline) if masked else b""
    payload = _recv_exact(sock, length, deadline) if length else b""
    if masked:
        payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    return opcode, fin, payload


class WebSocket:
    """A blocking RFC 6455 client socket with a hard deadline on every read."""

    def __init__(self, url: str, timeout_s: float) -> None:
        host, port, path = _validate_ws_url(url)
        deadline = time.monotonic() + timeout_s
        self._timeout_s = timeout_s
        self._sock = socket.create_connection((host, port), timeout=timeout_s)
        try:
            peername = self._sock.getpeername()
            if peername and not ipaddress.ip_address(peername[0]).is_loopback:
                raise CdpError(f"refusing non-loopback CDP peer {peername[0]}")
            _apply_deadline(self._sock, deadline)
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            request = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
            _send_all(self._sock, request.encode("ascii"), deadline)
            response = bytearray()
            while b"\r\n\r\n" not in response:
                _apply_deadline(self._sock, deadline)
                try:
                    chunk = self._sock.recv(4096)
                except OSError as exc:
                    raise CdpError(f"CDP handshake recv failed: {exc}") from exc
                if not chunk:
                    raise CdpError("CDP endpoint closed during websocket handshake")
                response.extend(chunk)
                if len(response) > _MAX_HANDSHAKE_BYTES:
                    raise CdpError("CDP websocket handshake headers exceeded 64 KiB")
            head = bytes(response).split(b"\r\n\r\n", 1)[0]
            if not head.startswith(b"HTTP/1.1 101"):
                lines = head.splitlines()
                raise CdpError(f"websocket upgrade refused: {lines[0] if lines else ''!r}")
            accept = base64.b64encode(hashlib.sha1((key + _GUID).encode("ascii")).digest()).decode()
            if accept.encode("ascii") not in head:
                raise CdpError("websocket handshake Sec-WebSocket-Accept mismatch")
        except Exception:
            self._sock.close()
            raise

    def send_text(self, text: str, timeout_s: float | None = None) -> None:
        payload = text.encode("utf-8")
        if len(payload) > _MAX_FRAME_BYTES:
            raise CdpError("outgoing CDP message exceeds 16 MiB cap")
        deadline = time.monotonic() + (
            getattr(self, "_timeout_s", 10.0) if timeout_s is None else timeout_s
        )
        _send_all(self._sock, encode_frame(payload), deadline)

    def recv_text(self, timeout_s: float | None = None) -> str:
        default_timeout = getattr(self, "_timeout_s", 10.0)
        deadline = time.monotonic() + (default_timeout if timeout_s is None else timeout_s)
        parts: list[bytes] = []
        total = 0
        while True:
            opcode, fin, payload = decode_frame(self._sock, deadline)
            if opcode == 0x8:
                raise CdpError("websocket closed by peer")
            if opcode == 0x9:  # ping -> pong
                _send_all(self._sock, encode_frame(payload, opcode=0xA), deadline)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x0, 0x1, 0x2):
                total += len(payload)
                if total > _MAX_FRAME_BYTES:
                    raise CdpError("fragmented CDP message exceeds 16 MiB cap")
                parts.append(payload)
                if fin:
                    return b"".join(parts).decode("utf-8")
                continue
            raise CdpError(f"unsupported websocket opcode {opcode}")

    def close(self) -> None:
        try:
            self._sock.sendall(encode_frame(b"", opcode=0x8))
        except OSError:
            pass
        self._sock.close()


class CdpSession:
    """One attached CDP page target."""

    def __init__(self, ws: WebSocket, timeout_s: float = 10.0) -> None:
        self._ws = ws
        self._timeout_s = timeout_s
        self._next_id = 1

    @classmethod
    def attach(cls, host: str, port: int, timeout_s: float = 10.0) -> CdpSession:
        if host not in _LOOPBACK_HOSTS:
            raise CdpError(f"CDP attach is loopback-only, got {host!r}")
        url = f"http://{host}:{port}/json/list"
        try:
            with urllib.request.urlopen(url, timeout=timeout_s) as resp:
                raw = resp.read(_MAX_TARGET_LIST_BYTES + 1)
            if len(raw) > _MAX_TARGET_LIST_BYTES:
                raise CdpError("CDP target list exceeded 1 MiB cap")
            targets = json.loads(raw.decode("utf-8"))
        except (OSError, urllib.error.URLError, ValueError) as exc:
            raise CdpError(f"cannot list CDP targets at {url}: {exc}") from exc
        if not isinstance(targets, list):
            raise CdpError("CDP target list was not a JSON array")
        pages = [t for t in targets if isinstance(t, dict) and t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
        if not pages:
            raise CdpError(f"no attachable page target at {url}")
        return cls(WebSocket(str(pages[0]["webSocketDebuggerUrl"]), timeout_s), timeout_s)

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        msg_id = self._next_id
        self._next_id += 1
        deadline = time.monotonic() + self._timeout_s
        self._ws.send_text(
            json.dumps({"id": msg_id, "method": method, "params": params or {}}),
            timeout_s=self._timeout_s,
        )
        for _ in range(_MAX_EVENT_FRAMES + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CdpError(f"CDP {method} exceeded its absolute deadline")
            reply = json.loads(self._ws.recv_text(remaining))
            if not isinstance(reply, dict):
                continue
            if reply.get("id") != msg_id:
                continue  # CDP event notification
            if "error" in reply:
                raise CdpError(f"CDP {method} failed: {reply['error']}")
            result = reply.get("result")
            return result if isinstance(result, dict) else {}
        raise CdpError(f"CDP {method} exceeded {_MAX_EVENT_FRAMES} event frames without a reply")

    def evaluate(self, expression: str) -> Any:
        result = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        if "exceptionDetails" in result:
            raise CdpError(f"page script raised: {result['exceptionDetails']}")
        remote = result.get("result") or {}
        return remote.get("value")

    def navigate(self, url: str) -> None:
        self.call("Page.enable")
        self.call("Page.navigate", {"url": url})

    def screenshot_png(self) -> bytes:
        self.call("Page.enable")
        data = self.call("Page.captureScreenshot", {"format": "png"}).get("data")
        if not isinstance(data, str):
            raise CdpError("Page.captureScreenshot returned no data")
        return base64.b64decode(data)

    def close(self) -> None:
        self._ws.close()
