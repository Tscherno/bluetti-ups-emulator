"""Decoding of the Bluetti IoT report payloads (Modbus-like register blocks inside MQTT PUBLISH)."""
from __future__ import annotations

import struct
import time
from dataclasses import dataclass, field


def crc16_modbus(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


@dataclass
class RegisterBlock:
    start: int
    values: list[int]
    cycle: int | None = None


class DecodeError(ValueError):
    pass


# Modbus address byte observed on the wire: 0x01 (Elite V2), 0x00 (FP main reports),
# 0x29 (FP battery/BMS blocks 6100/6300 - same layout, CRC-checked, capture 2026-12-17).
ADDR_BYTES = (0x00, 0x01, 0x29)


def decode_report(payload: bytes, check_crc: bool = True) -> RegisterBlock:
    """Decode one report payload.

    Layout (observed on EL30V2, IoT FW 8024.14):
      0-1  01 F8            header
      2-3  cycle counter    big endian
      4-9  unknown
      10   01 / 00          modbus address (Elite V2: 01, FP: 00)
      11   10               function code (write multiple registers)
      12-13 start register
      14-15 register count
      16   byte count
      17.. registers, big endian
      -2.. CRC16/MODBUS over payload[10:-2], little endian
    """
    if len(payload) < 19:
        raise DecodeError(f"payload too short ({len(payload)} bytes)")
    if payload[10] not in ADDR_BYTES or payload[11] != 0x10:
        raise DecodeError(f"unexpected function marker {payload[10:12].hex()}")
    start, count = struct.unpack_from("!HH", payload, 12)
    nbytes = payload[16]
    if count < 1 or nbytes != count * 2:
        raise DecodeError(f"bad count {count} / byte count {nbytes}")
    if len(payload) != 19 + nbytes:
        raise DecodeError(f"length {len(payload)} != {19 + nbytes}")
    if check_crc:
        want = struct.unpack_from("<H", payload, len(payload) - 2)[0]
        got = crc16_modbus(payload[10:-2])
        if want != got:
            raise DecodeError(f"crc mismatch {want:04x} != {got:04x}")
    values = list(struct.unpack_from(f"!{count}H", payload, 17))
    cycle = struct.unpack_from("!H", payload, 2)[0] if payload[0:2] == b"\x01\xf8" else None
    return RegisterBlock(start, values, cycle)


def encode_report(start: int, values: list[int], cycle: int = 0) -> bytes:
    """Inverse of decode_report (used by tests and the simulator)."""
    body = bytes([0x01, 0x10]) + struct.pack("!HHB", start, len(values), len(values) * 2)
    body += struct.pack(f"!{len(values)}H", *values)
    crc = crc16_modbus(body)
    return b"\x01\xf8" + struct.pack("!H", cycle) + b"\x00" * 6 + body + struct.pack("<H", crc)


def decode_read_response(payload: bytes, check_crc: bool = True) -> RegisterBlock:
    """Answer to a cloud poll (only while the app is open, ~1/s).

      0-1 01 F8 | 2 0F | 3-4 start register (echo of the request) | 5-9 ?
      10 01 | 11 03 | 12 byte count | 13.. registers BE | CRC16/MODBUS over [10:-2], LE
    """
    if len(payload) < 17 or payload[10] != 0x01 or payload[11] != 0x03:
        raise DecodeError("not a read response")
    nbytes = payload[12]
    if nbytes == 0 or nbytes % 2 or len(payload) != 15 + nbytes:
        raise DecodeError(f"bad read response length {len(payload)} / {nbytes}")
    if check_crc and struct.unpack_from("<H", payload, len(payload) - 2)[0] != crc16_modbus(payload[10:-2]):
        raise DecodeError("crc mismatch")
    start = struct.unpack_from("!H", payload, 3)[0]
    return RegisterBlock(start, list(struct.unpack_from(f"!{nbytes // 2}H", payload, 13)))


def encode_read_response(start: int, values: list[int]) -> bytes:
    body = bytes([0x01, 0x03, len(values) * 2]) + struct.pack(f"!{len(values)}H", *values)
    return (b"\x01\xf8\x0f" + struct.pack("!H", start) + b"\x00\x00\xc0\x00\x00" + body
            + struct.pack("<H", crc16_modbus(body)))


def decode_event(payload: bytes) -> dict[str, str]:
    """Spontaneous state-change message, e.g. '"ac_sw=1,dc_sw=1,pv_sw=0,grid_sw=0"'.

    Sent immediately on changes (grid loss arrives within ~1 s, the register reports only every 30 s).
      0-1 01 F8 | 2-9 ? | 10 01 | 11 49 | 12.. quoted key=value list | 2 bytes checksum
    """
    if len(payload) < 15 or payload[10] != 0x01 or payload[11] != 0x49:
        raise DecodeError("not an event")
    text = payload[12:-2].decode("ascii", "replace")
    if not (text.startswith('"') and text.endswith('"')):
        raise DecodeError("event without quotes")
    out = {}
    for part in text.strip('"').split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def encode_event(fields: dict[str, object]) -> bytes:
    text = ('"' + ",".join(f"{k}={v}" for k, v in fields.items()) + '"').encode()
    body = b"\x01\x49" + text
    return b"\x01\xf8\x02\x00\x00\x00\x00\xc0\x00\x00" + body + struct.pack("<H", crc16_modbus(body))


# --------------------------------------------------------------------------- profiles

@dataclass(frozen=True)
class Profile:
    """Register addresses and nominal values for one model family."""

    battery_v: int = 100      # /100 V (EL30V2 ~16.5 V = 5s LiFePO4, EL100V2 ~54 V = 16s)
    battery_a: int = 101      # /10 A, magnitude
    soc: int = 102
    charging_flag: int = 103  # 1 while charging (observed)
    time_remaining: int = 104
    model_str: int = 110
    dc_out_w: int = 140
    ac_out_w: int = 142
    pv_in_w: int = 144
    grid_in_w: int = 146
    grid_voltage: int = 1314  # /10 V
    ac_on: int = 2011
    dc_on: int = 2012
    eco_dc: int = 2014
    eco_ac: int = 2017
    eco_ac_hours: int = 2018
    eco_ac_threshold_w: int = 2019
    grid_in_signed: bool = False   # FP reports AC input power as inverted int16 (0xfef2 = -270 -> +270 W)
    battery_v_div: float = 100.0   # Elite V2: 0.01 V per count; FP: 0.1 V (reg 100 = 200 -> 20.0 V, 6S LiFePO4)
    capacity_wh: float = 0.0
    nominal_w: float = 0.0
    verified: bool = False


# "Elite V2 portable" family: the official integration drives EL30V2 and EL100V2 with the same
# OakPortableDevice class, so they very likely share the IoT register layout.
PROFILES: dict[str, Profile] = {
    "EL30V2": Profile(capacity_wh=288, nominal_w=600, verified=True),
    "EL100V2": Profile(capacity_wh=1024, nominal_w=1800, verified=True),  # live capture 2026-11-28
    "EL200V2": Profile(capacity_wh=2073.6, nominal_w=2600),
    # Bluetti FP, from live cloud capture 2026-12-17: registers cross-checked against the BLE
    # state.json of the same unit (soc 85, ac_in 256 W, 121.1 V, 169.1 h remaining, cells 3.33 V).
    # NOT yet verified in a real grid outage - line state relies on input voltage, not grid_sw.
    "FP": Profile(soc=102, time_remaining=104, model_str=110,
                  dc_out_w=140, ac_out_w=142, pv_in_w=144, grid_in_w=146,
                  grid_in_signed=True, battery_v_div=10.0, grid_voltage=1314,
                  ac_on=2011, dc_on=2012, eco_ac=2017, eco_ac_hours=2018,
                  eco_ac_threshold_w=2019, capacity_wh=920, nominal_w=1800),
}
DEFAULT_PROFILE = Profile()


def profile_for(model: str | None) -> Profile:
    if not model:
        return DEFAULT_PROFILE
    key = model.upper().replace(" ", "").replace("ELITE", "EL")
    return PROFILES.get(key, DEFAULT_PROFILE)


def decode_ascii_swapped(words: list[int]) -> str:
    raw = b"".join(struct.pack("<H", w) for w in words)
    return raw.split(b"\x00", 1)[0].decode("ascii", "replace").strip()


# --------------------------------------------------------------------------- live state

@dataclass
class DeviceState:
    key: str                      # serial (from topic) or peer ip
    model: str | None = None
    serial: str | None = None
    peer_ip: str | None = None
    registers: dict[int, int] = field(default_factory=dict)
    reg_time: dict[int, float] = field(default_factory=dict)
    last_report: float = 0.0
    reports: int = 0
    decode_errors: int = 0
    last_error: str | None = None
    connected: bool = False
    upstream: str = "-"           # "cloud", "local", "-"
    events: dict[str, tuple[str, float]] = field(default_factory=dict)  # key -> (value, time)
    polls: int = 0                # read responses seen (app open)

    def apply(self, block: RegisterBlock, now: float | None = None, poll: bool = False) -> None:
        now = now or time.time()
        for i, v in enumerate(block.values):
            self.registers[block.start + i] = v
            self.reg_time[block.start + i] = now
        self.last_report = now
        if poll:
            self.polls += 1
        else:
            self.reports += 1

    def apply_event(self, fields: dict[str, str], now: float | None = None) -> None:
        now = now or time.time()
        for k, v in fields.items():
            self.events[k] = (v, now)
        self.last_report = now

    def event(self, key: str) -> tuple[str, float] | None:
        return self.events.get(key)

    def reg(self, addr: int, max_age: float | None = None) -> int | None:
        if addr not in self.registers:
            return None
        if max_age is not None and time.time() - self.reg_time.get(addr, 0) > max_age:
            return None
        return self.registers[addr]

    @property
    def profile(self) -> Profile:
        return profile_for(self.model)

    def reported_model(self) -> str | None:
        p = self.profile
        words = [self.registers.get(p.model_str + i) for i in range(6)]
        if any(w is None for w in words):
            return None
        return decode_ascii_swapped(words) or None  # type: ignore[arg-type]


def parse_topic(topic: str) -> tuple[str, str, str] | None:
    """'PUB/EL30V2/2345...' -> ('PUB', 'EL30V2', '2345...')."""
    parts = topic.split("/")
    if len(parts) >= 3 and parts[0] in ("PUB", "SUB"):
        return parts[0], parts[1], "/".join(parts[2:])
    return None
