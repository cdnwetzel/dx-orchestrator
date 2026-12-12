"""Loopback-only CDP WebSocket framing."""
from __future__ import annotations

import socket
import threading

import pytest

from dx._cdp import CdpError, WebSocket, _validate_ws_url, decode_frame, encode_frame


class TestWebSocketFraming:
    def test_roundtrip_small_masked_frame(self):
        a, b = socket.socketpair()
        try:
            a.sendall(encode_frame(b'{"id":1,"result":{}}'))
            opcode, fin, payload = decode_frame(b)
            assert (opcode, fin, payload) == (0x1, True, b'{"id":1,"result":{}}')
        finally:
            a.close()
            b.close()

    @pytest.mark.parametrize("size", [0, 125, 126, 65535, 65536])
    def test_extended_lengths_and_binary_bytes(self, size: int):
        a, b = socket.socketpair()
        try:
            blob = bytes(i % 256 for i in range(size))
            # Frames above the socketpair send buffer must be written on a
            # second thread while the main thread reads, or sendall deadlocks.
            writer = threading.Thread(
                target=lambda: a.sendall(encode_frame(blob, opcode=0x2))
            )
            writer.start()
            opcode, fin, payload = decode_frame(b)
            writer.join(timeout=5)
            assert not writer.is_alive()
            assert opcode == 0x2 and fin is True and payload == blob
        finally:
            a.close()
            b.close()

    def test_unmasked_server_frame_decodes(self):
        a, b = socket.socketpair()
        try:
            a.sendall(encode_frame(b"pong", opcode=0xA, mask=False))
            opcode, _, payload = decode_frame(b)
            assert opcode == 0xA and payload == b"pong"
        finally:
            a.close()
            b.close()

    def test_non_loopback_websocket_url_is_refused(self):
        with pytest.raises(CdpError, match="non-loopback"):
            _validate_ws_url("ws://192.0.2.10:9222/devtools/page/1")
        with pytest.raises(CdpError, match="non-loopback"):
            _validate_ws_url("wss://example.invalid/devtools/page/1")

    def test_ping_is_answered_with_pong_and_skipped(self):
        server, client = socket.socketpair()
        try:
            server.sendall(encode_frame(b"hb", opcode=0x9, mask=False))
            server.sendall(encode_frame(b"hello", opcode=0x1, mask=False))

            ws = WebSocket.__new__(WebSocket)
            ws._sock = client
            assert ws.recv_text() == "hello"
            opcode, _, payload = decode_frame(server)
            assert opcode == 0xA and payload == b"hb"
        finally:
            client.close()
            server.close()

    def test_handshake_requires_matching_accept(self):
        server, client = socket.socketpair()
        client.settimeout(2.0)
        try:
            def _bad_server() -> None:
                try:
                    data = b""
                    while b"\r\n\r\n" not in data:
                        data += server.recv(4096)
                    server.sendall(
                        b"HTTP/1.1 101 Switching Protocols\r\n"
                        b"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                        b"Sec-WebSocket-Accept: bogus\r\n\r\n"
                    )
                except OSError:
                    pass

            t = threading.Thread(target=_bad_server)
            t.start()
            # Patch create_connection to use our socketpair for a loopback URL.

            orig = socket.create_connection
            socket.create_connection = lambda *a, **k: client  # type: ignore[assignment]
            try:
                with pytest.raises(CdpError, match="Accept mismatch"):
                    WebSocket("ws://127.0.0.1:9222/devtools/page/1", 2.0)
            finally:
                socket.create_connection = orig
            t.join(timeout=2)
        finally:
            client.close()
            server.close()


class TestCdpBounds:
    def test_oversized_frame_length_is_refused_before_allocation(self):
        import struct

        a, b = socket.socketpair()
        try:
            b.sendall(struct.pack("!BBQ", 0x81, 127, 64 * 1024 * 1024))
            with pytest.raises(CdpError, match="16 MiB|cap"):
                decode_frame(a)
        finally:
            a.close()
            b.close()

    def test_slow_drip_handshake_hits_absolute_deadline(self):
        import time

        a, b = socket.socketpair()
        orig = socket.create_connection
        socket.create_connection = lambda *args, **kwargs: a
        try:
            t0 = time.monotonic()
            with pytest.raises((CdpError, OSError)):
                WebSocket("ws://127.0.0.1:9222/devtools/page/1", 0.2)
            assert time.monotonic() - t0 < 1.0
        finally:
            socket.create_connection = orig
            a.close()
            b.close()

    def test_call_event_storm_hits_absolute_deadline(self):
        import time

        from dx._cdp import CdpSession, encode_frame

        a, b = socket.socketpair()
        ws = WebSocket.__new__(WebSocket)
        ws._sock = a
        ws._timeout_s = 0.15
        session = CdpSession(ws, 0.15)
        for i in range(5):
            b.sendall(encode_frame(f'{{"method":"Page.loadEventFired","params":{{"i":{i}}}}}'.encode()))
        try:
            t0 = time.monotonic()
            with pytest.raises((CdpError, OSError)):
                session.call("Runtime.evaluate")
            assert time.monotonic() - t0 < 1.0
        finally:
            a.close()
            b.close()

    def test_target_list_size_cap_is_enforced(self, monkeypatch):
        import io

        from dx._cdp import CdpSession

        class _BigResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda *a, **k: _BigResp(b"x" * (1024 * 1024 + 1)),
        )
        with pytest.raises(CdpError, match="1 MiB cap"):
            CdpSession.attach("127.0.0.1", 9222, 1.0)
