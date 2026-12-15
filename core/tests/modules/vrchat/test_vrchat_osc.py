"""OSC byte layout + a real UDP round-trip on an ephemeral local port."""
from __future__ import annotations

import socket
import struct

import pytest

from connor.modules.vrchat.osc import (OscSender, chatbox_input, chatbox_typing, encode_message,
                               osc_string)


def test_osc_string_padding():
    assert osc_string("") == b"\x00\x00\x00\x00"
    assert osc_string("abc") == b"abc\x00"                      # 3+1 = 4
    assert osc_string("abcd") == b"abcd\x00\x00\x00\x00"         # always >= 1 NUL
    assert osc_string("ab") == b"ab\x00\x00"
    for n in range(0, 13):
        b = osc_string("x" * n)
        assert len(b) % 4 == 0 and b[n] == 0 and len(b) - n <= 4


def test_osc_string_utf8():
    b = osc_string("é🤖")                                        # 2 + 4 bytes + NUL -> 8
    assert b == "é🤖".encode() + b"\x00\x00"


def test_chatbox_input_layout():
    pkt = chatbox_input("hi", True, False)
    assert pkt == (b"/chatbox/input\x00\x00"       # 14 chars + 2 NUL = 16
                   b",sTF\x00\x00\x00\x00"         # 4 + 4 NUL = 8
                   b"hi\x00\x00")
    assert len(pkt) % 4 == 0


def test_chatbox_input_flags():
    assert b",sFT\x00" in chatbox_input("x", False, True)
    assert b",sTT\x00" in chatbox_input("x", True, True)


def test_chatbox_typing_layout():
    assert chatbox_typing(True) == b"/chatbox/typing\x00,T\x00\x00"
    assert chatbox_typing(False) == b"/chatbox/typing\x00,F\x00\x00"


def test_bool_not_encoded_as_int_and_numbers():
    pkt = encode_message("/a", True, 7, 1.5, "s")
    assert pkt == (b"/a\x00\x00" + b",Tifs\x00\x00\x00" + struct.pack(">i", 7) + struct.pack(">f", 1.5)
                   + b"s\x00\x00\x00")


def test_bad_args():
    with pytest.raises(ValueError):
        encode_message("chatbox/input", "x")
    with pytest.raises(TypeError):
        encode_message("/a", b"bytes")


def test_udp_roundtrip_to_local_listener():
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.bind(("127.0.0.1", 0))
    rx.settimeout(2.0)
    port = rx.getsockname()[1]
    tx = OscSender()
    try:
        assert tx.send(chatbox_input("Hello VRChat", True, False), "127.0.0.1", port)
        data, _ = rx.recvfrom(4096)
        assert data == chatbox_input("Hello VRChat", True, False)
        assert tx.packets_sent == 1
    finally:
        tx.close()
        rx.close()


def test_send_to_closed_port_never_raises():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                                                   # nobody listening now
    tx = OscSender()
    try:
        for _ in range(3):                                      # ICMP unreachable must not break later sends
            tx.send(chatbox_typing(True), "127.0.0.1", port)
    finally:
        tx.close()
