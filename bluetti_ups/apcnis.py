"""apcupsd Network Information Server (NIS, default port 3551).

Wire format: every message is a 2-byte big-endian length followed by that many bytes.
Client sends "status" or "events"; server answers with one message per line and a
zero-length message as terminator. Unraid (UPS cable "Ether", type "Net"), apcupsd in
net mode, QNAP and the Home Assistant apcupsd integration all read this.
"""
from __future__ import annotations

import asyncio
import logging
import struct
import time

from . import __version__
from .hub import Entry, Hub
from .ups import UpsSnapshot

log = logging.getLogger(__name__)

# apcupsd status flag bits (include/defines.h)
UPS_ONLINE = 0x00000008
UPS_ONBATT = 0x00000010
UPS_OVERLOAD = 0x00000020
UPS_BATTLOW = 0x00000040
UPS_COMMLOST = 0x00000100
UPS_SHUTDOWN = 0x00000200
UPS_PLUGGED = 0x01000000
UPS_BATTPRESENT = 0x04000000


def _ts(t: float | None) -> str:
    if not t:
        return "N/A"
    return time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(t))


def status_lines(snap: UpsSnapshot, upsname: str, hostname: str, now: float | None = None) -> list[str]:
    now = now or time.time()
    flags = UPS_PLUGGED | UPS_BATTPRESENT
    live = not snap.stale or snap.estimated
    if not live:
        status = "COMMLOST"
        flags |= UPS_COMMLOST
    else:
        words = ["ONBATT" if snap.on_battery else "ONLINE"]
        flags |= UPS_ONBATT if snap.on_battery else UPS_ONLINE
        if snap.low_battery:
            words.append("LOWBATT")
            flags |= UPS_BATTLOW
        if snap.load_pct is not None and snap.load_pct > 100:
            words.append("OVERLOAD")
            flags |= UPS_OVERLOAD
        if snap.fsd:
            words.append("SHUTTING DOWN")
            flags |= UPS_SHUTDOWN
        if snap.estimated:
            words.append("COMMLOST")  # text only: a COMMLOST flag would make an apcupsd slave act on it
        status = " ".join(words)

    rows: list[tuple[str, str | None]] = [
        ("DATE", _ts(now)),
        ("HOSTNAME", hostname),
        ("VERSION", f"3.14.14 (31 May 2016) bluetti-ups-emulator {__version__}"),
        ("UPSNAME", upsname),
        ("CABLE", "Ethernet Link"),
        ("DRIVER", "BLUETTI IoT Emulator"),
        ("UPSMODE", "Stand Alone"),
        ("STARTTIME", _ts(snap.started)),
        ("MODEL", f"BLUETTI {snap.model}"),
        ("STATUS", status),
    ]
    if live:
        rows += [
            ("LINEV", f"{snap.input_voltage:.1f} Volts" if snap.input_voltage is not None else None),
            ("LOADPCT", f"{snap.load_pct:.1f} Percent" if snap.load_pct is not None else None),
            ("BCHARGE", f"{snap.charge:.1f} Percent" if snap.charge is not None else None),
            ("TIMELEFT", f"{snap.runtime_s / 60:.1f} Minutes" if snap.runtime_s is not None else None),
        ]
    rows += [
        ("MBATTCHG", f"{snap.low_battery_percent:.0f} Percent"),
        ("MINTIMEL", f"{snap.low_runtime_minutes:.0f} Minutes"),
        ("MAXTIME", "0 Seconds"),
    ]
    if live:
        rows.append(("OUTPUTV", f"{snap.output_voltage:.1f} Volts" if snap.output_voltage is not None else None))
    rows += [
        ("BATTV", f"{snap.battery_voltage:.1f} Volts" if snap.battery_voltage and live else None),
        ("SENSE", "Medium"),
        ("ALARMDEL", "No alarm"),
        ("LASTXFER", "Line voltage loss" if snap.transfers else "No transfers since turnon"),
        ("NUMXFERS", str(snap.transfers)),
        ("XONBATT", _ts(snap.on_battery_since) if snap.on_battery_since else None),
        ("TONBATT", f"{int(now - snap.on_battery_since) if snap.on_battery_since else 0} Seconds"),
        ("CUMONBATT", f"{int(snap.cumulative_on_battery_s)} Seconds"),
        ("XOFFBATT", _ts(snap.last_transfer_off) if snap.last_transfer_off else "N/A"),
        ("STATFLAG", f"0x{flags:08X}"),
        ("SERIALNO", snap.serial or "N/A"),
        ("NOMINV", f"{snap.nominal_voltage:.0f} Volts"),
        ("NOMOUTV", f"{snap.nominal_voltage:.0f} Volts"),
        ("NOMPOWER", f"{snap.nominal_w:.0f} Watts" if snap.nominal_w else None),
        ("FIRMWARE", "BLUETTI IoT"),
    ]
    lines = [f"{k:<9}: {v}\n" for k, v in rows if v is not None]
    end = f"{'END APC':<9}: {_ts(now)}\n"
    # header: "APC      : 001,<records>,<bytes>" - records/bytes include header and END APC line
    nrec = len(lines) + 2
    nbytes = sum(len(x) for x in lines) + len(end)
    head = f"{'APC':<9}: 001,{nrec:03d},{nbytes + 25:04d}\n"
    return [head, *lines, end]


def frame(text: str) -> bytes:
    data = text.encode("ascii", "replace")
    return struct.pack("!H", len(data)) + data


class ApcNisServer:
    def __init__(self, hub: Hub, host: str, port: int, entry: Entry):
        self.hub, self.host, self.port, self.entry = hub, host, port, entry
        self.server: asyncio.base_events.Server | None = None

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._client, self.host, self.port)
        log.info("apcupsd NIS on %s:%d -> %s", self.host, self.port, self.entry.config.name)

    def respond(self, command: str) -> bytes:
        command = command.strip().lower()
        if command == "status":
            snap = self.hub.snapshot(self.entry)
            lines = status_lines(snap, self.entry.config.name, self.hub.cfg.hostname)
        elif command == "events":
            lines = []
        else:
            lines = ["Invalid command\n"]
        return b"".join(frame(x) for x in lines) + b"\x00\x00"

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                hdr = await asyncio.wait_for(reader.readexactly(2), timeout=300)
                (n,) = struct.unpack("!H", hdr)
                if n == 0 or n > 512:
                    break
                cmd = (await asyncio.wait_for(reader.readexactly(n), timeout=30)).decode("ascii", "replace")
                writer.write(self.respond(cmd))
                await writer.drain()
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()

    async def close(self) -> None:
        if self.server:
            self.server.close()
            await self.server.wait_closed()
