"""Authenticated, length-prefixed messages between the session and its pilots.

Every message on the wire is one frame::

    [4-byte big-endian body length][body][32-byte HMAC-SHA256(secret, body)]

where the body is::

    [4-byte big-endian header length][UTF-8 JSON header][binary blobs]

The header carries the message type, the pool nonce, a per-direction
strictly increasing sequence number and the blob descriptors.  The secret is
never sent; the handshake proves both sides know it (the server sends a random
challenge and checks the pilot's HMAC answer) and every later frame carries an
HMAC over its own bytes.  A frame with a bad MAC, wrong nonce or a sequence
number that does not advance is refused.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import select
import socket
import struct
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

PROTOCOL_VERSION = 1
MAC_SIZE = hashlib.sha256().digest_size
# One request payload and its files, or a failure's capped packrat (50 MB).
MAX_MESSAGE_BYTES = 256 * 1024 * 1024
# All a peer may send before it has proved it holds the secret: the auth answer is
# a few hundred bytes, so nothing unknown can make us buffer more than this.
PREAUTH_MAX_BYTES = 4096
# Both sides send a heartbeat this often while a connection is quiet.
HEARTBEAT_S = 5.0
# No message (heartbeat included) for this long means the peer is dead.
HEARTBEAT_TIMEOUT_S = 60.0
# How long the handshake may take before the peer is refused.
AUTH_TIMEOUT_S = 10.0
_LENGTH = struct.Struct(">I")


class ProtocolError(Exception):
    """A malformed or invalid message."""


class AuthenticationError(ProtocolError):
    """A peer that could not prove it knows the pool secret."""


class ReplayError(AuthenticationError):
    """A valid-looking message that was already used (nonce/sequence)."""


@dataclass(frozen=True)
class Message:
    type: str
    data: dict
    blobs: dict[str, bytes]
    nonce: str
    seq: int


def _mac(secret: bytes, body: bytes) -> bytes:
    return hmac.new(secret, body, hashlib.sha256).digest()


def auth_answer(secret: bytes, nonce: str, challenge: bytes) -> str:
    """The pilot's HMAC answer to the server's challenge (never the secret)."""
    message = b"longhaul-pilot-auth\0" + nonce.encode("utf-8") + b"\0" + challenge
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def encode_frame(secret: bytes, header: Mapping[str, object],
                 blobs: Mapping[str, bytes] | None = None) -> bytes:
    """One wire frame: length-prefixed body followed by its HMAC."""
    blob_map = blobs or {}
    descriptors = []
    parts: list[bytes] = []
    offset = 0
    for name, value in blob_map.items():
        if not isinstance(name, str) or not isinstance(value, (bytes, bytearray, memoryview)):
            raise TypeError("blob names must be strings and blob values bytes")
        data = bytes(value)
        descriptors.append({"name": name, "offset": offset, "size": len(data)})
        parts.append(data)
        offset += len(data)
    doc = dict(header)
    doc["v"] = PROTOCOL_VERSION
    doc["blobs"] = descriptors
    header_bytes = json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    body = _LENGTH.pack(len(header_bytes)) + header_bytes + b"".join(parts)
    if len(body) > MAX_MESSAGE_BYTES:
        raise ProtocolError(
            f"message is too large ({len(body)} > {MAX_MESSAGE_BYTES} bytes)")
    return _LENGTH.pack(len(body)) + body + _mac(secret, body)


def decode_frame(secret: bytes, frame: bytes) -> tuple[dict, dict[str, bytes]]:
    """Verify a frame's HMAC and return (header, blobs)."""
    if len(frame) < _LENGTH.size + _LENGTH.size + MAC_SIZE:
        raise ProtocolError("message frame is too short")
    body_length = _LENGTH.unpack(frame[:_LENGTH.size])[0]
    if body_length > MAX_MESSAGE_BYTES:
        raise ProtocolError(
            f"message is too large ({body_length} > {MAX_MESSAGE_BYTES} bytes)")
    if len(frame) != _LENGTH.size + body_length + MAC_SIZE:
        raise ProtocolError("message frame length does not match its prefix")
    body = frame[_LENGTH.size:_LENGTH.size + body_length]
    mac = frame[_LENGTH.size + body_length:]
    expected = _mac(secret, body)
    if not hmac.compare_digest(mac, expected):
        raise AuthenticationError("message authentication failed")
    if len(body) < _LENGTH.size:
        raise ProtocolError("message body is truncated")
    header_length = _LENGTH.unpack(body[:_LENGTH.size])[0]
    header_end = _LENGTH.size + header_length
    if header_end > len(body):
        raise ProtocolError("message header is truncated")
    try:
        header = json.loads(body[_LENGTH.size:header_end].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise ProtocolError(f"unreadable message header: {error}") from None
    if not isinstance(header, dict):
        raise ProtocolError("message header is not an object")
    if header.get("v") != PROTOCOL_VERSION:
        raise ProtocolError(f"unknown protocol version {header.get('v')!r}")
    blob_area = body[header_end:]
    blobs: dict[str, bytes] = {}
    descriptors = header.get("blobs", [])
    if not isinstance(descriptors, list):
        raise ProtocolError("message blob table is not a list")
    for item in descriptors:
        if not isinstance(item, dict):
            raise ProtocolError("invalid blob descriptor")
        name = item.get("name")
        offset = item.get("offset")
        size = item.get("size")
        if (not isinstance(name, str)
                or isinstance(offset, bool) or not isinstance(offset, int)
                or isinstance(size, bool) or not isinstance(size, int)
                or offset < 0 or size < 0
                or offset + size > len(blob_area)):
            raise ProtocolError("blob descriptor is out of bounds")
        if name in blobs:
            raise ProtocolError(f"duplicate blob {name!r}")
        blobs[name] = blob_area[offset:offset + size]
    return header, blobs


class FrameReader:
    """Reads length-prefixed frames from a socket with select-based waits."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.limit = MAX_MESSAGE_BYTES
        self._buffer = bytearray()

    def _pop_frame(self) -> bytes | None:
        if len(self._buffer) < _LENGTH.size:
            return None
        body_length = _LENGTH.unpack(self._buffer[:_LENGTH.size])[0]
        if body_length > self.limit:
            raise ProtocolError(
                f"incoming message is too large ({body_length} > {self.limit})")
        total = _LENGTH.size + body_length + MAC_SIZE
        if len(self._buffer) < total:
            return None
        frame = bytes(self._buffer[:total])
        del self._buffer[:total]
        return frame

    def read_frame(self, *, deadline: float | None = None,
                   stop: Callable[[], bool] | None = None,
                   tick_s: float = 0.25) -> bytes | None:
        """The next frame, None when `stop` fires, TimeoutError at `deadline`."""
        while True:
            if stop is not None and stop():
                return None
            frame = self._pop_frame()
            if frame is not None:
                return frame
            timeout = tick_s
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("timed out waiting for a message")
                timeout = min(timeout, remaining)
            try:
                readable, _, _ = select.select([self.sock], [], [], max(0.0, timeout))
            except (OSError, ValueError) as error:
                raise EOFError(f"connection closed: {error}") from None
            if not readable:
                continue
            try:
                chunk = self.sock.recv(65536)
            except (ConnectionResetError, BrokenPipeError) as error:
                raise EOFError(f"connection reset: {error}") from None
            except OSError as error:
                raise EOFError(f"connection closed: {error}") from None
            if not chunk:
                raise EOFError("connection closed")
            self._buffer.extend(chunk)


class Channel:
    """Authenticated framed messages over one socket."""

    def __init__(self, sock: socket.socket, secret: bytes, nonce: str) -> None:
        self.sock = sock
        self.secret = secret
        self.nonce = nonce
        self._reader = FrameReader(sock)
        self._send_lock = threading.Lock()
        self._send_seq = 0
        self._recv_seq = -1
        self._closed = False

    def limit_incoming(self, limit: int) -> None:
        """Refuse any later frame whose declared length exceeds `limit` bytes."""
        self._reader.limit = limit

    @property
    def next_send_seq(self) -> int:
        with self._send_lock:
            return self._send_seq

    def send_message(self, msg_type: str, data: Mapping[str, object] | None = None,
                     blobs: Mapping[str, bytes] | None = None, *,
                     seq: int | None = None) -> None:
        with self._send_lock:
            if self._closed:
                raise OSError("connection is closed")
            number = self._send_seq if seq is None else int(seq)
            header = {
                "v": PROTOCOL_VERSION,
                "type": msg_type,
                "nonce": self.nonce,
                "seq": number,
                "data": dict(data or {}),
            }
            frame = encode_frame(self.secret, header, blobs)
            try:
                self.sock.sendall(frame)
            except OSError:
                self._closed = True
                raise
            self._send_seq = max(self._send_seq, number + 1)

    def recv_message(self, *, deadline: float | None = None,
                     stop: Callable[[], bool] | None = None) -> Message | None:
        raw = self._reader.read_frame(deadline=deadline, stop=stop)
        if raw is None:
            return None
        header, blobs = decode_frame(self.secret, raw)
        nonce = header.get("nonce")
        if nonce != self.nonce:
            raise ReplayError(f"message nonce {nonce!r} does not match this session")
        seq = header.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int):
            raise ProtocolError("message sequence number is not an integer")
        if seq <= self._recv_seq:
            raise ReplayError(
                f"replayed or out-of-order message (seq {seq} after {self._recv_seq})")
        self._recv_seq = seq
        msg_type = header.get("type")
        data = header.get("data")
        if not isinstance(msg_type, str) or not isinstance(data, dict):
            raise ProtocolError("message type or data is malformed")
        return Message(msg_type, data, blobs, nonce, seq)

    def close(self) -> None:
        self._closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def server_handshake(sock: socket.socket, secret: bytes, nonce: str, *,
                     timeout_s: float = AUTH_TIMEOUT_S) -> Channel:
    """Challenge the connecting peer and return its authenticated channel."""
    channel = Channel(sock, secret, nonce)
    channel.limit_incoming(PREAUTH_MAX_BYTES)
    try:
        challenge = os.urandom(32)
        channel.send_message("challenge", {"challenge": challenge.hex()}, seq=0)
        deadline = time.monotonic() + timeout_s
        message = channel.recv_message(deadline=deadline)
        if message is None or message.type != "auth":
            raise AuthenticationError("peer did not authenticate")
        response = message.data.get("response")
        expected = auth_answer(secret, nonce, challenge)
        if not isinstance(response, str) or not hmac.compare_digest(response, expected):
            raise AuthenticationError("wrong challenge answer")
        channel.limit_incoming(MAX_MESSAGE_BYTES)
        channel.send_message("auth_ok", {"heartbeat_s": HEARTBEAT_S}, seq=1)
    except AuthenticationError:
        channel.close()
        raise
    except TimeoutError:
        channel.close()
        raise AuthenticationError("no authentication answer before the deadline") from None
    except (EOFError, OSError, ProtocolError) as error:
        channel.close()
        raise AuthenticationError(f"authentication failed: {error}") from None
    return channel


def client_handshake(sock: socket.socket, secret: bytes, nonce: str, *,
                     timeout_s: float = AUTH_TIMEOUT_S) -> Channel:
    """Answer the server's challenge and return the authenticated channel."""
    channel = Channel(sock, secret, nonce)
    try:
        deadline = time.monotonic() + timeout_s
        message = channel.recv_message(deadline=deadline)
        if message is None or message.type != "challenge" or message.seq != 0:
            raise AuthenticationError("expected a challenge from the session")
        raw_challenge = message.data.get("challenge")
        if not isinstance(raw_challenge, str):
            raise AuthenticationError("challenge is malformed")
        try:
            challenge = bytes.fromhex(raw_challenge)
        except ValueError:
            raise AuthenticationError("challenge is malformed") from None
        channel.send_message(
            "auth", {"response": auth_answer(secret, nonce, challenge)}, seq=0)
        reply = channel.recv_message(deadline=deadline)
        if reply is None or reply.type != "auth_ok":
            raise AuthenticationError("session refused authentication")
    except AuthenticationError:
        channel.close()
        raise
    except TimeoutError:
        channel.close()
        raise AuthenticationError(
            "no reply from the session before the deadline") from None
    except (EOFError, OSError, ProtocolError) as error:
        channel.close()
        raise AuthenticationError(f"authentication failed: {error}") from None
    return channel
