"""Minimal read-only SNMP v1/v2c agent serving the standard UPS-MIB (RFC 1628).

Enough for NAS systems that monitor a UPS via SNMP (UGREEN, Synology "SNMP UPS", NUT's snmp-ups driver
with mibs=ietf, Zabbix, ...). Supports Get, GetNext and GetBulk; Set is answered with an error.
"""
from __future__ import annotations

import asyncio
import bisect
import logging
import time

from . import __version__
from .hub import Entry, Hub
from .ups import UpsSnapshot

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------- BER

INTEGER, OCTET_STRING, NULL, OID, SEQUENCE = 0x02, 0x04, 0x05, 0x06, 0x30
COUNTER32, GAUGE32, TIMETICKS = 0x41, 0x42, 0x43
NO_SUCH_OBJECT, NO_SUCH_INSTANCE, END_OF_MIB = 0x80, 0x81, 0x82
GET, GETNEXT, RESPONSE, SET, GETBULK = 0xA0, 0xA1, 0xA2, 0xA3, 0xA5

ERR_NO_SUCH_NAME, ERR_READ_ONLY, ERR_GEN = 2, 4, 5  # v1 codes; v2c uses notWritable(17) for Set
ERR_NOT_WRITABLE = 17


class BerError(ValueError):
    pass


def enc_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def tlv(tag: int, value: bytes) -> bytes:
    return bytes([tag]) + enc_len(len(value)) + value


def enc_int(v: int, tag: int = INTEGER) -> bytes:
    if tag == INTEGER:
        n = max(1, (v + (v < 0)).bit_length() // 8 + 1)
        return tlv(tag, v.to_bytes(n, "big", signed=True))
    v &= 0xFFFFFFFF  # unsigned 32-bit types
    b = v.to_bytes(max(1, (v.bit_length() + 7) // 8), "big")
    if b[0] & 0x80:
        b = b"\x00" + b
    return tlv(tag, b)


def enc_oid(oid: tuple[int, ...]) -> bytes:
    out = bytearray()
    for sub in (oid[0] * 40 + oid[1], *oid[2:]):
        chunk = [sub & 0x7F]
        sub >>= 7
        while sub:
            chunk.append(0x80 | (sub & 0x7F))
            sub >>= 7
        out.extend(reversed(chunk))
    return tlv(OID, bytes(out))


def dec_tlv(data: bytes, pos: int) -> tuple[int, bytes, int]:
    if pos + 2 > len(data):
        raise BerError("truncated")
    tag, n = data[pos], data[pos + 1]
    pos += 2
    if n & 0x80:
        k = n & 0x7F
        if k == 0 or k > 4 or pos + k > len(data):
            raise BerError("bad length")
        n = int.from_bytes(data[pos:pos + k], "big")
        pos += k
    if pos + n > len(data):
        raise BerError("truncated value")
    return tag, data[pos:pos + n], pos + n


def dec_int(b: bytes) -> int:
    return int.from_bytes(b, "big", signed=True) if b else 0


def dec_oid(b: bytes) -> tuple[int, ...]:
    if not b:
        raise BerError("empty oid")
    subs, v = [], 0
    for byte in b:
        v = (v << 7) | (byte & 0x7F)
        if not byte & 0x80:
            subs.append(v)
            v = 0
    first = subs[0]
    head = (first // 40, first % 40) if first < 80 else (2, first - 80)
    return (*head, *subs[1:])


def dec_seq(b: bytes) -> list[tuple[int, bytes]]:
    items, pos = [], 0
    while pos < len(b):
        tag, val, pos = dec_tlv(b, pos)
        items.append((tag, val))
    return items


def oid_str(oid: tuple[int, ...]) -> str:
    return ".".join(map(str, oid))


def parse_oid(s: str) -> tuple[int, ...]:
    return tuple(int(x) for x in s.strip(".").split("."))


# --------------------------------------------------------------------------- MIB

UPS = (1, 3, 6, 1, 2, 1, 33)
SYS = (1, 3, 6, 1, 2, 1, 1)
ALARM_ON_BATTERY = UPS + (1, 6, 3, 2)
ALARM_LOW_BATTERY = UPS + (1, 6, 3, 3)
ALARM_OUTPUT_OVERLOAD = UPS + (1, 6, 3, 7)

Value = tuple[int, object]  # (tag, python value)


def _i(v) -> int:
    return int(round(v)) if v is not None else 0


class UpsMib:
    """Builds the OID -> value table for one device from a UpsSnapshot."""

    def __init__(self, hub: Hub, entry: Entry):
        self.hub, self.entry = hub, entry
        self.started = time.time()

    def table(self) -> dict[tuple[int, ...], Value]:
        snap: UpsSnapshot = self.hub.snapshot(self.entry)
        live = not snap.stale or snap.estimated
        cfg = self.entry.config
        ticks = int((time.time() - self.started) * 100)
        t: dict[tuple[int, ...], Value] = {
            SYS + (1, 0): (OCTET_STRING, f"BLUETTI {snap.model} UPS (bluetti-ups-emulator {__version__})"),
            SYS + (2, 0): (OID, UPS),
            SYS + (3, 0): (TIMETICKS, ticks),
            SYS + (4, 0): (OCTET_STRING, ""),
            SYS + (5, 0): (OCTET_STRING, cfg.name),
            SYS + (6, 0): (OCTET_STRING, ""),
            SYS + (7, 0): (INTEGER, 72),
            # upsIdent
            UPS + (1, 1, 1, 0): (OCTET_STRING, "BLUETTI"),
            UPS + (1, 1, 2, 0): (OCTET_STRING, snap.model),
            UPS + (1, 1, 3, 0): (OCTET_STRING, snap.serial or ""),
            UPS + (1, 1, 4, 0): (OCTET_STRING, f"bluetti-ups-emulator {__version__}"),
            UPS + (1, 1, 5, 0): (OCTET_STRING, cfg.name),
            UPS + (1, 1, 6, 0): (OCTET_STRING, ""),
        }
        if live:
            if snap.low_battery:
                bstatus = 3 if (snap.charge or 0) > 0 else 4
            else:
                bstatus = 2
            on_batt_s = int(time.time() - snap.on_battery_since) if snap.on_battery_since else 0
            alarms = []
            if snap.on_battery:
                alarms.append(ALARM_ON_BATTERY)
            if snap.low_battery:
                alarms.append(ALARM_LOW_BATTERY)
            if snap.load_pct is not None and snap.load_pct > 100:
                alarms.append(ALARM_OUTPUT_OVERLOAD)
            t.update({
                # upsBattery
                UPS + (1, 2, 1, 0): (INTEGER, bstatus),
                UPS + (1, 2, 2, 0): (INTEGER, on_batt_s),
                UPS + (1, 2, 3, 0): (INTEGER, _i((snap.runtime_s or 0) / 60)),
                UPS + (1, 2, 4, 0): (INTEGER, _i(snap.charge)),
                UPS + (1, 2, 5, 0): (INTEGER, _i((snap.battery_voltage or 0) * 10)),
                UPS + (1, 2, 6, 0): (INTEGER, _i((snap.battery_current or 0) * 10)),
                # upsInput
                UPS + (1, 3, 1, 0): (COUNTER32, snap.transfers),
                UPS + (1, 3, 2, 0): (INTEGER, 1),
                UPS + (1, 3, 3, 1, 1, 1): (INTEGER, 1),
                UPS + (1, 3, 3, 1, 2, 1): (INTEGER, 500 if snap.online else 0),
                UPS + (1, 3, 3, 1, 3, 1): (INTEGER, _i(snap.input_voltage)),
                UPS + (1, 3, 3, 1, 5, 1): (INTEGER, _i(snap.grid_in_w)),
                # upsOutput: source 3 = normal, 5 = battery
                UPS + (1, 4, 1, 0): (INTEGER, 5 if snap.on_battery else 3),
                UPS + (1, 4, 2, 0): (INTEGER, 500),
                UPS + (1, 4, 3, 0): (INTEGER, 1),
                UPS + (1, 4, 4, 1, 1, 1): (INTEGER, 1),
                UPS + (1, 4, 4, 1, 2, 1): (INTEGER, _i(snap.output_voltage)),
                UPS + (1, 4, 4, 1, 4, 1): (INTEGER, _i(snap.load_w)),
                UPS + (1, 4, 4, 1, 5, 1): (INTEGER, _i(snap.load_pct)),
                # upsAlarm
                UPS + (1, 6, 1, 0): (GAUGE32, len(alarms)),
            })
            for i, a in enumerate(alarms, 1):
                t[UPS + (1, 6, 2, 1, 1, i)] = (INTEGER, i)
                t[UPS + (1, 6, 2, 1, 2, i)] = (OID, a)
                t[UPS + (1, 6, 2, 1, 3, i)] = (TIMETICKS, ticks)
        else:
            t[UPS + (1, 2, 1, 0)] = (INTEGER, 1)  # batteryStatus unknown
            t[UPS + (1, 6, 1, 0)] = (GAUGE32, 0)
        t.update({
            # upsConfig
            UPS + (1, 9, 1, 0): (INTEGER, _i(snap.nominal_voltage)),
            UPS + (1, 9, 2, 0): (INTEGER, 500),
            UPS + (1, 9, 3, 0): (INTEGER, _i(snap.nominal_voltage)),
            UPS + (1, 9, 4, 0): (INTEGER, 500),
            UPS + (1, 9, 5, 0): (INTEGER, _i(snap.nominal_w)),
            UPS + (1, 9, 6, 0): (INTEGER, _i(snap.nominal_w)),
            UPS + (1, 9, 7, 0): (INTEGER, _i(snap.low_runtime_minutes)),
        })
        return t


def enc_value(tag: int, v) -> bytes:
    if tag == OCTET_STRING:
        return tlv(OCTET_STRING, str(v).encode("utf-8"))
    if tag == OID:
        return enc_oid(v)
    if tag in (NULL, NO_SUCH_OBJECT, NO_SUCH_INSTANCE, END_OF_MIB):
        return bytes([tag, 0])
    return enc_int(int(v), tag)


# --------------------------------------------------------------------------- agent

class SnmpAgent:
    def __init__(self, hub: Hub, host: str, port: int, entry: Entry, community: str = "public"):
        self.hub, self.host, self.port, self.entry = hub, host, port, entry
        self.community = community.encode()
        self.mib = UpsMib(hub, entry)
        self.transport: asyncio.DatagramTransport | None = None
        self._seen: set[str] = set()

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self.transport, _ = await loop.create_datagram_endpoint(
            lambda: _Proto(self), local_addr=(self.host, self.port))
        log.info("SNMP agent (UPS-MIB) on udp %s:%d -> %s", self.host, self.port, self.entry.config.name)

    async def close(self) -> None:
        if self.transport:
            self.transport.close()

    def handle(self, data: bytes, peer: str = "?") -> bytes | None:
        try:
            tag, body, _ = dec_tlv(data, 0)
            if tag != SEQUENCE:
                return None
            msg = dec_seq(body)
            version = dec_int(msg[0][1])
            community = msg[1][1]
            pdu_tag, pdu = msg[2]
            if version not in (0, 1):
                return None
            if community != self.community:
                log.warning("SNMP %s: wrong community", peer)
                return None
            fields = dec_seq(pdu)
            req_id = dec_int(fields[0][1])
            p1, p2 = dec_int(fields[1][1]), dec_int(fields[2][1])
            oids = [dec_oid(dec_seq(vb)[0][1]) for _, vb in dec_seq(fields[3][1])]
        except (BerError, IndexError, ValueError) as exc:
            log.debug("SNMP %s: bad packet (%s)", peer, exc)
            return None
        key = f"{peer}|{pdu_tag}|{','.join(oid_str(o) for o in oids)}"
        if key not in self._seen and len(self._seen) < 500:  # each distinct request once, for diagnosing NAS clients
            self._seen.add(key)
            kind = {GET: "GET", GETNEXT: "GETNEXT", GETBULK: "GETBULK", SET: "SET"}.get(pdu_tag, hex(pdu_tag))
            log.info("SNMP %s v%s %s %s", peer, "1" if version == 0 else "2c", kind,
                     ", ".join(oid_str(o) for o in oids[:6]))

        table = self.mib.table()
        keys = sorted(table)
        v1 = version == 0
        err, err_idx, out = 0, 0, []

        def nxt(oid):
            i = bisect.bisect_right(keys, oid)
            return keys[i] if i < len(keys) else None

        if pdu_tag == GET:
            for i, oid in enumerate(oids, 1):
                if oid in table:
                    out.append((oid, *table[oid]))
                elif v1:
                    err, err_idx = ERR_NO_SUCH_NAME, i
                    break
                else:
                    out.append((oid, NO_SUCH_OBJECT, None))
        elif pdu_tag == GETNEXT:
            for i, oid in enumerate(oids, 1):
                k = nxt(oid)
                if k is not None:
                    out.append((k, *table[k]))
                elif v1:
                    err, err_idx = ERR_NO_SUCH_NAME, i
                    break
                else:
                    out.append((oid, END_OF_MIB, None))
        elif pdu_tag == GETBULK and not v1:
            non_rep, max_rep = max(p1, 0), max(min(p2, 50), 0)
            for oid in oids[:non_rep]:
                k = nxt(oid)
                out.append((k, *table[k]) if k else (oid, END_OF_MIB, None))
            cursors = list(oids[non_rep:])
            for _ in range(max_rep):
                if not cursors:
                    break
                done = True
                for j, oid in enumerate(cursors):
                    k = nxt(oid) if oid is not None else None
                    if k is None:
                        out.append((oid or oids[-1], END_OF_MIB, None))
                        cursors[j] = None
                    else:
                        out.append((k, *table[k]))
                        cursors[j] = k
                        done = False
                if done:
                    break
        elif pdu_tag == SET:
            err, err_idx = (ERR_READ_ONLY if v1 else ERR_NOT_WRITABLE), 1
        else:
            return None

        if err:  # echo request varbinds with NULL values
            out = [(o, NULL, None) for o in oids]
        vbs = b"".join(tlv(SEQUENCE, enc_oid(o) + enc_value(t, v)) for o, t, v in out)
        pdu_out = enc_int(req_id) + enc_int(err) + enc_int(err_idx) + tlv(SEQUENCE, vbs)
        return tlv(SEQUENCE, enc_int(version) + tlv(OCTET_STRING, self.community) + tlv(RESPONSE, pdu_out))


class _Proto(asyncio.DatagramProtocol):
    def __init__(self, agent: SnmpAgent):
        self.agent = agent
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        reply = self.agent.handle(data, addr[0])
        if reply and self.transport:
            self.transport.sendto(reply, addr)


# helpers for tests / tools
def build_request(pdu_tag: int, oids: list[tuple[int, ...]], community: str = "public", version: int = 1,
                  req_id: int = 1, p1: int = 0, p2: int = 0) -> bytes:
    vbs = b"".join(tlv(SEQUENCE, enc_oid(o) + bytes([NULL, 0])) for o in oids)
    pdu = enc_int(req_id) + enc_int(p1) + enc_int(p2) + tlv(SEQUENCE, vbs)
    return tlv(SEQUENCE, enc_int(version) + tlv(OCTET_STRING, community.encode()) + tlv(pdu_tag, pdu))


def parse_response(data: bytes) -> tuple[int, list[tuple[tuple[int, ...], int, object]]]:
    _, body, _ = dec_tlv(data, 0)
    msg = dec_seq(body)
    fields = dec_seq(msg[2][1])
    err = dec_int(fields[1][1])
    out = []
    for _, vb in dec_seq(fields[3][1]):
        (_, o), (t, v) = dec_seq(vb)
        if t == OCTET_STRING:
            val: object = v.decode("utf-8", "replace")
        elif t == OID:
            val = dec_oid(v)
        elif t in (INTEGER,):
            val = dec_int(v)
        elif t in (COUNTER32, GAUGE32, TIMETICKS):
            val = int.from_bytes(v, "big")
        else:
            val = None
        out.append((dec_oid(o), t, val))
    return err, out


