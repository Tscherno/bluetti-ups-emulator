"""Network UPS Tools (upsd) protocol server, enough for Synology, UGREEN, TrueNAS, upsmon, Home Assistant."""
from __future__ import annotations

import asyncio
import logging
import shlex
import time

from . import __version__
from .hub import Entry, Hub
from .ups import UpsSnapshot

log = logging.getLogger(__name__)

VER = f"Network UPS Tools upsd 2.8.1 - bluetti-ups-emulator {__version__}"


def _q(value) -> str:
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _num(v: float | None, digits: int = 1) -> str | None:
    if v is None:
        return None
    return str(int(round(v))) if digits == 0 else f"{v:.{digits}f}"


_TRANSLIT = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss",
                           "–": "-", "—": "-"})


def _ascii(text: str | None) -> str | None:
    """NUT clients (NAS firmware) are not all UTF-8 safe."""
    if text is None:
        return None
    return text.translate(_TRANSLIT).encode("ascii", "replace").decode()


def nut_vars(snap: UpsSnapshot, cfg_desc: str = "") -> dict[str, str]:
    v: dict[str, str | None] = {
        "battery.charge": _num(snap.charge, 0),
        "battery.charge.low": _num(snap.low_battery_percent, 0),
        "battery.runtime": _num(snap.runtime_s, 0),
        "battery.runtime.low": _num(snap.low_runtime_minutes * 60, 0),
        "battery.type": "LiFePO4",
        "battery.voltage": _num(snap.battery_voltage, 2),
        "battery.current": _num(snap.battery_current, 1),
        "device.mfr": "BLUETTI",
        "device.model": snap.model,
        "device.serial": snap.serial,
        "device.type": "ups",
        "driver.name": "bluetti-ups-emulator",
        "driver.version": __version__,
        "driver.parameter.pollinterval": "5",
        "input.voltage": _num(snap.input_voltage),
        "input.voltage.nominal": _num(snap.nominal_voltage, 0),
        "input.realpower": _num(snap.grid_in_w, 0),
        "output.voltage": _num(snap.output_voltage),
        "output.voltage.nominal": _num(snap.nominal_voltage, 0),
        "ups.mfr": "BLUETTI",
        "ups.model": snap.model,
        "ups.serial": snap.serial,
        "ups.status": snap.nut_status,
        "ups.load": _num(snap.load_pct, 0),
        "ups.realpower": _num(snap.load_w, 0),
        "ups.realpower.nominal": _num(snap.nominal_w, 0) if snap.nominal_w else None,
        "ups.power.nominal": _num(snap.nominal_w, 0) if snap.nominal_w else None,
        "ups.beeper.status": "disabled",
        "ups.type": "online",
        "ups.description": cfg_desc or f"BLUETTI {snap.model}",
        "ups.alarm": _ascii(snap.alarm_text),
    }
    return {k: val for k, val in v.items() if val is not None}


class NutServer:
    """One listening port; may expose several devices under different ups names."""

    def __init__(self, hub: Hub, host: str, port: int, entries: list[Entry]):
        self.hub, self.host, self.port = hub, host, port
        self.by_name = {e.config.nut.ups_name: e for e in entries if e.config}
        self.logins: dict[str, int] = {n: 0 for n in self.by_name}
        self._seen: set[str] = set()
        self.server: asyncio.base_events.Server | None = None

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._client, self.host, self.port)
        log.info("NUT server on %s:%d -> %s", self.host, self.port,
                 ", ".join(f"{n} ({e.config.name})" for n, e in self.by_name.items()))

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        sess = {"user": None, "password": None, "login": None}
        ip = peer[0] if peer else "?"
        first_time = f"conn|{ip}" not in self._seen
        self._seen.add(f"conn|{ip}")
        log.log(logging.INFO if first_time else logging.DEBUG, "NUT client %s connected to port %d", ip, self.port)
        try:
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=3600)
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                reply, close = self.handle(text, sess)
                shown = "PASSWORD ***" if text.upper().startswith("PASSWORD") else text
                lines = reply.count("\n")
                first = reply.split("\n", 1)[0]
                more = f" (+{lines - 1} lines)" if lines > 1 else ""
                # each distinct (client, command, reply-kind) once at INFO, repeats at DEBUG - NAS clients poll every few s
                key = f"{peer[0] if peer else '?'}|{' '.join(shown.split()[:2])}|{first.split(' ', 1)[0]}"
                level = logging.INFO if key not in self._seen and len(self._seen) < 500 else logging.DEBUG
                self._seen.add(key)
                log.log(level, "NUT %s:%d > %s  < %s%s", peer[0] if peer else "?", self.port, shown, first, more)
                if reply:
                    writer.write(reply.encode())
                    await writer.drain()
                if close:
                    break
        except (asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            self.session_closed(sess)
            writer.close()
            log.debug("NUT client %s disconnected", ip)

    def session_closed(self, sess: dict) -> None:
        name = sess["login"]
        if name in self.logins:
            self.logins[name] -= 1
            if self.logins[name] == 0:
                self.by_name[name].tracker.nut_idle_since = time.time()

    def _name(self, requested: str) -> str | None:
        """Map a requested UPS name to a configured one. A port that serves exactly one device accepts any
        name, because some NAS clients (UGREEN "Network UPS slave", ...) use a fixed name you cannot set."""
        if requested in self.by_name:
            return requested
        if len(self.by_name) == 1 and requested:
            return next(iter(self.by_name))
        return None

    # pure function of (command, session) -> reply, used by tests too
    def handle(self, line: str, sess: dict) -> tuple[str, bool]:
        try:
            args = shlex.split(line)
        except ValueError:
            return "ERR INVALID-ARGUMENT\n", False
        if not args:
            return "", False
        cmd = args[0].upper()
        a = args[1:]

        if cmd == "VER":
            return VER + "\n", False
        if cmd == "NETVER":
            return "1.3\n", False
        if cmd == "HELP":
            return "Commands: HELP VER GET LIST SET INSTCMD LOGIN LOGOUT USERNAME PASSWORD STARTTLS\n", False
        if cmd == "STARTTLS":
            return "ERR FEATURE-NOT-CONFIGURED\n", False
        if cmd == "USERNAME":
            if not a:
                return "ERR INVALID-ARGUMENT\n", False
            if sess["user"] is not None:
                return "ERR ALREADY-SET-USERNAME\n", False
            sess["user"] = a[0]
            return "OK\n", False
        if cmd == "PASSWORD":
            if not a:
                return "ERR INVALID-ARGUMENT\n", False
            if sess["password"] is not None:
                return "ERR ALREADY-SET-PASSWORD\n", False
            sess["password"] = a[0]
            return "OK\n", False
        if cmd == "LOGOUT":
            return "OK Goodbye\n", True
        if cmd in ("LOGIN", "MASTER", "PRIMARY"):
            if not a:
                return "ERR INVALID-ARGUMENT\n", False
            name = self._name(a[0])
            if name is None:
                return "ERR UNKNOWN-UPS\n", False
            if not self._auth_ok(sess):
                return "ERR ACCESS-DENIED\n", False
            if cmd == "LOGIN":
                if sess["login"]:
                    return "ERR ALREADY-LOGGED-IN\n", False
                sess["login"] = name
                self.logins[name] += 1
                self.by_name[name].tracker.nut_idle_since = None
                return "OK\n", False
            return ("OK MASTER-GRANTED\n" if cmd == "MASTER" else "OK PRIMARY-GRANTED\n"), False
        if cmd == "FSD":
            name = self._name(a[0]) if a else None
            if name is None:
                return "ERR UNKNOWN-UPS\n", False
            if not self._auth_ok(sess):
                return "ERR ACCESS-DENIED\n", False
            entry = self.by_name[name]
            entry.tracker.fsd = True
            if self.logins[name] == 0 and entry.tracker.nut_idle_since is None:
                entry.tracker.nut_idle_since = time.time()  # set without a login: nobody will log out
            log.warning("%s: forced shutdown (FSD) set by NUT client", entry.config.name)
            return "OK FSD-SET\n", False
        if cmd == "LIST":
            return self._list(a), False
        if cmd == "GET":
            return self._get(a), False
        if cmd == "SET":
            return "ERR ACCESS-DENIED\n", False
        if cmd == "INSTCMD":
            return "ERR CMD-NOT-SUPPORTED\n", False
        return "ERR UNKNOWN-COMMAND\n", False

    def _auth_ok(self, sess: dict) -> bool:
        if not self.hub.cfg.nut_require_auth:
            return True
        users = self.hub.cfg.nut_users
        return sess["user"] in users and users[sess["user"]] == sess["password"]

    def _vars(self, name: str) -> dict[str, str] | None:
        e = self.by_name[name]
        snap = self.hub.snapshot(e)
        if snap.stale and not snap.estimated:
            return None
        return nut_vars(snap, e.config.nut.description)

    def _list(self, a: list[str]) -> str:
        if not a:
            return "ERR INVALID-ARGUMENT\n"
        what = a[0].upper()
        if what == "UPS":
            lines = ["BEGIN LIST UPS"]
            for n, e in self.by_name.items():
                lines.append(f"UPS {n} {_q(e.config.nut.description or 'BLUETTI ' + (e.state.model or e.config.model or ''))}")
            lines.append("END LIST UPS")
            return "\n".join(lines) + "\n"
        if len(a) < 2:
            return "ERR INVALID-ARGUMENT\n"
        ups = a[1]
        name = self._name(ups)
        if name is None:
            return "ERR UNKNOWN-UPS\n"
        if what == "VAR":
            vars_ = self._vars(name)
            if vars_ is None:
                return "ERR DATA-STALE\n"
            body = [f"VAR {ups} {k} {_q(v)}" for k, v in sorted(vars_.items())]
            return "\n".join([f"BEGIN LIST VAR {ups}", *body, f"END LIST VAR {ups}"]) + "\n"
        if what in ("CMD", "RW", "CLIENT"):
            return f"BEGIN LIST {what} {ups}\nEND LIST {what} {ups}\n"
        if what in ("ENUM", "RANGE"):
            if len(a) < 3:
                return "ERR INVALID-ARGUMENT\n"
            return f"BEGIN LIST {what} {ups} {a[2]}\nEND LIST {what} {ups} {a[2]}\n"
        return "ERR INVALID-ARGUMENT\n"

    def _get(self, a: list[str]) -> str:
        if len(a) < 2:
            return "ERR INVALID-ARGUMENT\n"
        what, ups = a[0].upper(), a[1]
        name = self._name(ups)
        if name is None:
            return "ERR UNKNOWN-UPS\n"
        if what == "NUMLOGINS":
            return f"NUMLOGINS {ups} {self.logins.get(name, 0)}\n"
        if what == "UPSDESC":
            e = self.by_name[name]
            return f"UPSDESC {ups} {_q(e.config.nut.description or 'BLUETTI ' + (e.state.model or ''))}\n"
        if len(a) < 3:
            return "ERR INVALID-ARGUMENT\n"
        var = a[2]
        if what == "VAR":
            vars_ = self._vars(name)
            if vars_ is None:
                return "ERR DATA-STALE\n"
            if var not in vars_:
                return "ERR VAR-NOT-SUPPORTED\n"
            return f"VAR {ups} {var} {_q(vars_[var])}\n"
        if what == "TYPE":
            numeric = var.split(".")[-1] in ("charge", "runtime", "voltage", "load", "realpower", "nominal", "low",
                                             "pollinterval")
            return f"TYPE {ups} {var} {'NUMBER' if numeric else 'STRING:64'}\n"
        if what == "DESC":
            return f"DESC {ups} {var} {_q('Description unavailable')}\n"
        if what == "CMDDESC":
            return f"CMDDESC {ups} {var} {_q('Description unavailable')}\n"
        return "ERR INVALID-ARGUMENT\n"

    async def close(self) -> None:
        if self.server:
            self.server.close()
            await self.server.wait_closed()
