"""Pilot TCP protocol: framing, HMAC authentication and replay refusal."""

from __future__ import annotations

import socket
import struct
import threading

import pytest

from longhaul.pilot_protocol import (
    MAX_MESSAGE_BYTES,
    PREAUTH_MAX_BYTES,
    AuthenticationError,
    Channel,
    ProtocolError,
    ReplayError,
    auth_answer,
    client_handshake,
    decode_frame,
    encode_frame,
    server_handshake,
)

SECRET = b"0123456789abcdef0123456789abcdef"
NONCE = "pool-nonce-123"


def test_frame_roundtrip_carries_json_and_binary_blobs():
    frame = encode_frame(
        SECRET,
        {"type": "work", "nonce": NONCE, "seq": 3,
         "data": {"request_id": "r1", "unicode": "µs"}},
        {"root/a.sp": b"* deck\n", "root/b.bin": b"\x00\x01\xff"},
    )
    header, blobs = decode_frame(SECRET, frame)
    assert header["type"] == "work" and header["nonce"] == NONCE
    assert header["seq"] == 3 and header["data"]["unicode"] == "µs"
    assert blobs == {"root/a.sp": b"* deck\n", "root/b.bin": b"\x00\x01\xff"}
    # The secret never appears in the encoded bytes.
    assert SECRET not in frame


def test_frame_rejects_bad_mac_and_tampering():
    frame = encode_frame(SECRET, {"type": "x", "nonce": NONCE, "seq": 1})
    with pytest.raises(AuthenticationError):
        decode_frame(b"x" * 32, frame)
    tampered = bytearray(frame)
    tampered[8] ^= 0xFF
    with pytest.raises(AuthenticationError):
        decode_frame(SECRET, bytes(tampered))
    with pytest.raises(ProtocolError):
        decode_frame(SECRET, frame[:-5])


def _pair():
    left, right = socket.socketpair()
    left.settimeout(5)
    right.settimeout(5)
    return left, right


def test_handshake_authenticates_both_sides_and_never_sends_the_secret():
    left, right = _pair()
    result = {}

    def server():
        try:
            result["channel"] = server_handshake(left, SECRET, NONCE, timeout_s=5)
        except BaseException as error:  # noqa: BLE001 - asserted below
            result["error"] = error

    thread = threading.Thread(target=server, daemon=True)
    thread.start()
    channel = client_handshake(right, SECRET, NONCE, timeout_s=5)
    thread.join(timeout=5)
    assert "channel" in result and "error" not in result
    channel.send_message("hello", {"pilot": "p1"})
    message = result["channel"].recv_message(deadline=None)
    assert message is not None and message.type == "hello"
    assert message.data["pilot"] == "p1"
    for sock in (left, right):
        sock.close()


def test_wrong_secret_is_refused():
    left, right = _pair()
    result = {}

    def server():
        try:
            server_handshake(left, SECRET, NONCE, timeout_s=2)
        except BaseException as error:  # noqa: BLE001 - asserted below
            result["error"] = error

    thread = threading.Thread(target=server, daemon=True)
    thread.start()
    with pytest.raises(AuthenticationError):
        client_handshake(right, b"z" * 32, NONCE, timeout_s=2)
    thread.join(timeout=5)
    assert isinstance(result.get("error"), AuthenticationError)
    left.close()
    right.close()


def test_authenticated_channel_refuses_wrong_nonce_and_replayed_sequence():
    left, right = _pair()
    server = Channel(left, SECRET, NONCE)

    hello = {"type": "result", "nonce": NONCE, "seq": 1, "data": {"ok": True}}
    raw = encode_frame(SECRET, hello)
    # First delivery is accepted.
    right.sendall(raw)
    first = server.recv_message(deadline=None)
    assert first is not None and first.seq == 1
    # Replaying the exact same frame is refused by the sequence number.
    right.sendall(raw)
    with pytest.raises(ReplayError):
        server.recv_message(deadline=None)
    # A frame with a valid MAC but another nonce is refused too.
    other = encode_frame(SECRET, {**hello, "nonce": "another", "seq": 2})
    right.sendall(other)
    with pytest.raises(ReplayError):
        server.recv_message(deadline=None)
    assert auth_answer(SECRET, NONCE, b"challenge") != auth_answer(
        SECRET, NONCE, b"other")
    left.close()
    right.close()


def test_handshake_refuses_an_unauthorized_auth_message():
    left, right = _pair()
    result = {}

    def server():
        try:
            server_handshake(left, SECRET, NONCE, timeout_s=2)
        except BaseException as error:  # noqa: BLE001
            result["error"] = error

    thread = threading.Thread(target=server, daemon=True)
    thread.start()
    # The peer receives the real challenge but answers with the wrong HMAC.
    challenge_channel = Channel(right, SECRET, NONCE)
    message = challenge_channel.recv_message(deadline=None)
    assert message is not None and message.type == "challenge"
    challenge_channel.send_message(
        "auth", {"response": "0" * 64}, seq=0)
    thread.join(timeout=5)
    assert isinstance(result.get("error"), AuthenticationError)
    left.close()
    right.close()


def test_oversized_frame_is_refused_before_reading_it():
    left, right = _pair()
    right.sendall(struct.pack(">I", MAX_MESSAGE_BYTES + 1))
    reader = Channel(left, SECRET, NONCE)
    with pytest.raises(ProtocolError):
        reader.recv_message(deadline=None)
    left.close()
    right.close()


def test_handshake_refuses_a_large_frame_before_authentication():
    """An unknown peer must not be able to make us buffer a full-size frame."""
    left, right = _pair()
    result = {}

    def server():
        try:
            server_handshake(left, SECRET, NONCE, timeout_s=30)
        except BaseException as error:  # noqa: BLE001 - asserted below
            result["error"] = error

    thread = threading.Thread(target=server, daemon=True)
    thread.start()
    challenge = Channel(right, SECRET, NONCE).recv_message(deadline=None)
    assert challenge is not None and challenge.type == "challenge"
    # Only the length prefix: the refusal must not wait for the body.
    right.sendall(struct.pack(">I", PREAUTH_MAX_BYTES + 1))
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert isinstance(result.get("error"), AuthenticationError)
    assert "too large" in str(result["error"])
    right.close()


def test_authentication_lifts_the_frame_limit():
    left, right = _pair()
    result = {}

    def server():
        channel = server_handshake(left, SECRET, NONCE, timeout_s=5)
        result["message"] = channel.recv_message(deadline=None)

    thread = threading.Thread(target=server, daemon=True)
    thread.start()
    channel = client_handshake(right, SECRET, NONCE, timeout_s=5)
    channel.send_message("result", {}, {"waveform": b"x" * (4 * PREAUTH_MAX_BYTES)})
    thread.join(timeout=5)
    assert len(result["message"].blobs["waveform"]) == 4 * PREAUTH_MAX_BYTES
    left.close()
    right.close()
