"""Minimal OSC 1.0 encoder + UDP sender (no dependencies).

Message layout:  address (OSC-string) | type tags (OSC-string, starts with ",") | args
* OSC-string: UTF-8 bytes, at least one NUL terminator, padded with NULs to a multiple of 4.
* bool -> type tag T / F, no argument bytes.
* int  -> "i", big-endian int32;  float -> "f", big-endian float32.
"""
from __future__ import annotations

import logging
import socket
import struct

log = logging.getLogger(__name__)


def osc_string(s: str) -> bytes:
    b = s.encode("utf-8") + b"\x00"
    return b + b"\x00" * (-len(b) % 4)


def encode_message(address: str, *args) -> bytes:
    if not address.startswith("/"):
        raise ValueError(f"OSC address must start with '/': {address!r}")
    tags = ","
    data = b""
    for a in args:
        if isinstance(a, bool):              # before int: bool is an int subclass
            tags += "T" if a else "F"
        elif isinstance(a, int):
            tags += "i"
            data += struct.pack(">i", a)
        elif isinstance(a, float):
            tags += "f"
            data += struct.pack(">f", a)
        elif isinstance(a, str):
            tags += "s"
            data += osc_string(a)
        else:
            raise TypeError(f"unsupported OSC argument type: {type(a).__name__}")
    return osc_string(address) + osc_string(tags) + data


def chatbox_input(text: str, send_now: bool = True, notify: bool = False) -> bytes:
    """VRChat `/chatbox/input s b n`."""
    return encode_message("/chatbox/input", text, bool(send_now), bool(notify))


def chatbox_typing(on: bool) -> bytes:
    """VRChat `/chatbox/typing b`."""
    return encode_message("/chatbox/typing", bool(on))


class OscSender:
    """Fire-and-forget UDP sender. Never raises on send (VRChat may not be running)."""

    def __init__(self) -> None:
        self._sock: socket.socket | None = None
        self.packets_sent = 0
        self.last_error = ""

    def _socket(self) -> socket.socket:
        if self._sock is None:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setblocking(False)
            # Windows: an ICMP "port unreachable" (VRChat not listening) would otherwise make
            # the next socket call fail with WSAECONNRESET.
            if hasattr(socket, "SIO_UDP_CONNRESET"):
                try:
                    s.ioctl(socket.SIO_UDP_CONNRESET, False)
                except OSError:
                    pass
            self._sock = s
        return self._sock

    def send(self, packet: bytes, host: str, port: int) -> bool:
        try:
            self._socket().sendto(packet, (host, int(port)))
        except OSError as e:
            self.last_error = f"{type(e).__name__}: {e}"
            log.debug("OSC send to %s:%s failed: %s", host, port, e)
            return False
        self.packets_sent += 1
        self.last_error = ""
        return True

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None
