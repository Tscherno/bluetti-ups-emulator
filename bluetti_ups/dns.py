"""Tiny DNS A-record resolver that asks public servers directly.

The LAN resolver is expected to point the Bluetti hostnames at *this* container, so the
proxy must bypass it to find the real cloud broker.
"""
from __future__ import annotations

import asyncio
import logging
import random
import socket
import struct
import time

log = logging.getLogger(__name__)
_cache: dict[str, tuple[float, list[str]]] = {}


def build_query(name: str, qid: int) -> bytes:
    q = struct.pack("!HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    for label in name.rstrip(".").split("."):
        q += bytes([len(label)]) + label.encode()
    return q + b"\x00" + struct.pack("!HH", 1, 1)


def _skip_name(data: bytes, pos: int) -> int:
    while True:
        n = data[pos]
        if n == 0:
            return pos + 1
        if n & 0xC0 == 0xC0:
            return pos + 2
        pos += n + 1


def parse_response(data: bytes, qid: int) -> tuple[list[str], int]:
    rid, flags, qd, an, _, _ = struct.unpack_from("!HHHHHH", data, 0)
    if rid != qid or not flags & 0x8000:
        raise ValueError("not our answer")
    if flags & 0x000F:
        raise ValueError(f"rcode {flags & 0xF}")
    pos = 12
    for _ in range(qd):
        pos = _skip_name(data, pos) + 4
    ips, ttl_min = [], 3600
    for _ in range(an):
        pos = _skip_name(data, pos)
        rtype, _, ttl, rdlen = struct.unpack_from("!HHIH", data, pos)
        pos += 10
        if rtype == 1 and rdlen == 4:
            ips.append(socket.inet_ntoa(data[pos:pos + 4]))
            ttl_min = min(ttl_min, ttl)
        pos += rdlen
    return ips, ttl_min


class _Proto(asyncio.DatagramProtocol):
    def __init__(self, fut: asyncio.Future):
        self.fut = fut

    def datagram_received(self, data, addr):
        if not self.fut.done():
            self.fut.set_result(data)

    def error_received(self, exc):
        if not self.fut.done():
            self.fut.set_exception(exc)


async def query(name: str, server: str, timeout: float = 2.0) -> tuple[list[str], int]:
    loop = asyncio.get_running_loop()
    qid = random.randint(0, 0xFFFF)
    fut = loop.create_future()
    transport, _ = await loop.create_datagram_endpoint(lambda: _Proto(fut), remote_addr=(server, 53))
    try:
        transport.sendto(build_query(name, qid))
        data = await asyncio.wait_for(fut, timeout)
        return parse_response(data, qid)
    finally:
        transport.close()


async def resolve(name: str, servers: list[str], fallback: list[str]) -> list[str]:
    try:
        socket.inet_aton(name)
        return [name]
    except OSError:
        pass
    hit = _cache.get(name)
    if hit and hit[0] > time.time():
        return hit[1]
    for server in servers:
        try:
            ips, ttl = await query(name, server)
            if ips:
                _cache[name] = (time.time() + max(ttl, 60), ips)
                return ips
        except Exception as exc:  # noqa: BLE001
            log.debug("DNS %s via %s failed: %s", name, server, exc)
    if hit:
        return hit[1]
    if fallback:
        log.warning("could not resolve %s via %s, using fallback %s", name, servers, fallback)
    return list(fallback)
