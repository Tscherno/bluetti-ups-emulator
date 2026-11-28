"""Minimal MQTT 3.1.1 framing: incremental stream parser and the few packets a broker must send."""
from __future__ import annotations

import struct
import time
from dataclasses import dataclass, field

VENDOR = 0  # Bluetti pre-MQTT frame: kind(2) size(2) body, first byte always 0x00
CONNECT, CONNACK, PUBLISH, PUBACK, PUBREC, PUBREL, PUBCOMP = 1, 2, 3, 4, 5, 6, 7
SUBSCRIBE, SUBACK, UNSUBSCRIBE, UNSUBACK, PINGREQ, PINGRESP, DISCONNECT = 8, 9, 10, 11, 12, 13, 14

MAX_PACKET = 256 * 1024

# Wire time in the vendor kind-1 reply is UTC-8h according to ha-bluetti-local; the broker
# replaces this with the offset it observes in real cloud replies.
vendor_time_offset = -8 * 3600


class MqttError(ValueError):
    pass


@dataclass
class Packet:
    type: int
    flags: int
    body: bytes
    raw: bytes

    # decoded lazily by helpers below
    topic: str | None = None
    payload: bytes | None = None
    packet_id: int | None = None
    qos: int = 0
    extra: dict = field(default_factory=dict)


class StreamParser:
    """Feed raw TCP bytes, get complete MQTT packets back."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[Packet]:
        self._buf.extend(data)
        out: list[Packet] = []
        while True:
            pkt = self._next()
            if pkt is None:
                return out
            out.append(pkt)

    def _next(self) -> Packet | None:
        buf = self._buf
        if len(buf) < 2:
            return None
        if buf[0] == 0x00:
            if len(buf) < 4:
                return None
            kind, size = struct.unpack_from("!HH", buf, 0)
            if size > 1024:
                raise MqttError(f"vendor frame too large ({size})")
            if len(buf) < 4 + size:
                return None
            raw = bytes(buf[: 4 + size])
            del buf[: 4 + size]
            return Packet(VENDOR, 0, raw[4:], raw, extra={"kind": kind})
        mult, length, pos = 1, 0, 1
        while True:
            if pos >= len(buf):
                return None
            byte = buf[pos]
            length += (byte & 0x7F) * mult
            pos += 1
            if not byte & 0x80:
                break
            mult *= 128
            if pos > 4:
                raise MqttError("remaining length too long")
        if length > MAX_PACKET:
            raise MqttError(f"packet too large ({length})")
        if len(buf) < pos + length:
            return None
        raw = bytes(buf[: pos + length])
        del buf[: pos + length]
        ptype, flags = raw[0] >> 4, raw[0] & 0x0F
        if ptype == 0:
            raise MqttError("invalid packet type 0")
        pkt = Packet(ptype, flags, raw[pos:], raw)
        _decode(pkt)
        return pkt


def _read_str(body: bytes, pos: int) -> tuple[str, int]:
    if pos + 2 > len(body):
        raise MqttError("truncated string")
    (n,) = struct.unpack_from("!H", body, pos)
    pos += 2
    if pos + n > len(body):
        raise MqttError("truncated string")
    return body[pos : pos + n].decode("utf-8", "replace"), pos + n


def _decode(pkt: Packet) -> None:
    b = pkt.body
    if pkt.type == PUBLISH:
        pkt.qos = (pkt.flags >> 1) & 0x03
        pkt.topic, pos = _read_str(b, 0)
        if pkt.qos:
            (pkt.packet_id,) = struct.unpack_from("!H", b, pos)
            pos += 2
        pkt.payload = b[pos:]
    elif pkt.type in (PUBACK, PUBREC, PUBREL, PUBCOMP, UNSUBACK, SUBACK, UNSUBSCRIBE, SUBSCRIBE):
        if len(b) >= 2:
            (pkt.packet_id,) = struct.unpack_from("!H", b, 0)
        if pkt.type == SUBSCRIBE:
            topics, pos = [], 2
            while pos < len(b):
                t, pos = _read_str(b, pos)
                pos += 1  # requested QoS
                topics.append(t)
            pkt.extra["topics"] = topics
    elif pkt.type == CONNECT:
        proto, pos = _read_str(b, 0)
        if pos + 4 > len(b):
            raise MqttError("truncated CONNECT")
        level, cflags = b[pos], b[pos + 1]
        (keepalive,) = struct.unpack_from("!H", b, pos + 2)
        pos += 4
        client_id, pos = _read_str(b, pos)
        info = {"protocol": proto, "level": level, "keepalive": keepalive, "client_id": client_id}
        if cflags & 0x04:  # will
            _, pos = _read_str(b, pos)
            _, pos = _read_str(b, pos)
        if cflags & 0x80:
            info["username"], pos = _read_str(b, pos)
        # password deliberately not decoded/kept
        pkt.extra.update(info)


def encode_length(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n % 128
        n //= 128
        if n:
            byte |= 0x80
        out.append(byte)
        if not n:
            return bytes(out)


def build_publish(topic: str, payload: bytes, qos: int = 0, packet_id: int = 1) -> bytes:
    t = topic.encode()
    body = struct.pack("!H", len(t)) + t
    if qos:
        body += struct.pack("!H", packet_id)
    body += payload
    return bytes([(PUBLISH << 4) | (qos << 1)]) + encode_length(len(body)) + body


def connack() -> bytes:
    return b"\x20\x02\x00\x00"


def puback(pid: int) -> bytes:
    return b"\x40\x02" + struct.pack("!H", pid)


def pubrec(pid: int) -> bytes:
    return b"\x50\x02" + struct.pack("!H", pid)


def pubcomp(pid: int) -> bytes:
    return b"\x70\x02" + struct.pack("!H", pid)


def suback(pid: int, count: int) -> bytes:
    body = struct.pack("!H", pid) + b"\x00" * max(count, 1)
    return bytes([SUBACK << 4]) + encode_length(len(body)) + body


def unsuback(pid: int) -> bytes:
    return b"\xb0\x02" + struct.pack("!H", pid)


def pingresp() -> bytes:
    return b"\xd0\x00"


def local_broker_reply(pkt: Packet) -> tuple[bytes | None, bool]:
    """Reply a broker would send for a client packet. Returns (reply, close_connection)."""
    t = pkt.type
    if t == VENDOR:
        kind = pkt.extra.get("kind")
        if kind == 1:   # communication module id -> answer with wire time
            return b"\x00\x01\x00\x04" + struct.pack("!I", (int(time.time()) + vendor_time_offset) & 0xFFFFFFFF), False
        if kind == 2:   # "<MODEL>&<serial>" -> ack
            return b"\x00\x02\x00\x01\x01", False
        return None, False
    if t == CONNECT:
        return connack(), False
    if t == PUBLISH:
        if pkt.qos == 1 and pkt.packet_id is not None:
            return puback(pkt.packet_id), False
        if pkt.qos == 2 and pkt.packet_id is not None:
            return pubrec(pkt.packet_id), False
        return None, False
    if t == PUBREL and pkt.packet_id is not None:
        return pubcomp(pkt.packet_id), False
    if t == SUBSCRIBE and pkt.packet_id is not None:
        return suback(pkt.packet_id, len(pkt.extra.get("topics", []))), False
    if t == UNSUBSCRIBE and pkt.packet_id is not None:
        return unsuback(pkt.packet_id), False
    if t == PINGREQ:
        return pingresp(), False
    if t == DISCONNECT:
        return None, True
    return None, False
