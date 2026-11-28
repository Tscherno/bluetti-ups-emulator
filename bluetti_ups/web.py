"""Small read-only status page (HTML + JSON) for setup and debugging."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import time
from dataclasses import asdict

from . import __version__
from .hub import Hub

log = logging.getLogger(__name__)


def status_json(hub: Hub) -> dict:
    now = time.time()
    out = {"version": __version__, "time": now, "devices": []}
    for e in hub.entries:
        s = e.state
        d = {
            "name": e.config.name if e.config else None,
            "configured": e.config is not None,
            "model": s.model, "serial": s.serial, "ip": s.peer_ip,
            "connected": s.connected, "upstream": s.upstream,
            "reports": s.reports, "decode_errors": s.decode_errors, "last_error": s.last_error,
            "last_report_age_s": round(now - s.last_report, 1) if s.last_report else None,
            "reported_model": s.reported_model(),
            "registers": {str(k): v for k, v in sorted(s.registers.items())},
        }
        if e.config:
            snap = hub.snapshot(e)
            d["ups"] = {**asdict(snap), "nut_status": snap.nut_status}
            d["nut"] = {"port": e.config.nut.port, "ups_name": e.config.nut.ups_name} if e.config.nut.port else None
            d["apcupsd"] = {"port": e.config.apcupsd.port} if e.config.apcupsd.port else None
            d["snmp"] = {"port": e.config.snmp.port} if e.config.snmp.port else None
            d["warnings"] = snap.warnings
        out["devices"].append(d)
    return out


def _fmt(v, unit="", digits=0):
    if v is None:
        return "–"
    return f"{v:.{digits}f}{unit}" if isinstance(v, float) else f"{v}{unit}"


def status_html(hub: Hub) -> str:
    data = status_json(hub)
    rows = []
    for d in data["devices"]:
        u = d.get("ups") or {}
        status = "STALE" if u.get("stale", True) else u.get("nut_status", "")
        color = "#c62828" if status == "STALE" or "OB" in status.split() else "#2e7d32"
        ports = []
        if d.get("nut"):
            ports.append(f"NUT :{d['nut']['port']} ({html.escape(d['nut']['ups_name'])})")
        if d.get("apcupsd"):
            ports.append(f"apcupsd :{d['apcupsd']['port']}")
        if d.get("snmp"):
            ports.append(f"SNMP udp :{d['snmp']['port']}")
        warn = "".join(f"<div>⚠ {html.escape(w)}</div>" for w in d.get("warnings") or [])
        warn_row = (f'<tr><td colspan=9 style="background:#fff3e0;color:#b71c1c;font-weight:bold">{warn}</td></tr>'
                    if warn else "")
        rows.append(f"""<tr>
<td><b>{html.escape(d['name'] or '(unconfigured)')}</b><br><small>{html.escape(str(d['model']))} · {html.escape(str(d['serial']))}<br>{html.escape(str(d['ip']))}</small></td>
<td style="color:{color};font-weight:bold">{html.escape(status)}</td>
<td>{_fmt(u.get('charge'), ' %')}</td>
<td>{_fmt((u.get('runtime_s') or 0) / 60 if u.get('runtime_s') is not None else None, ' min')}</td>
<td>{_fmt(u.get('load_w'), ' W')} <small>({_fmt(u.get('load_pct'), ' %')})</small></td>
<td>{_fmt(u.get('input_voltage'), ' V', 1)} <small>/ {_fmt(u.get('grid_in_w'), ' W')}</small></td>
<td>{'yes' if d['connected'] else 'no'} <small>({html.escape(d['upstream'])})</small></td>
<td>{d['reports']} <small>({_fmt(d['last_report_age_s'], ' s ago')})</small></td>
<td><small>{'<br>'.join(ports) or '–'}</small></td></tr>{warn_row}""")
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta http-equiv="refresh" content="5">
<title>Bluetti UPS emulator</title>
<style>body{{font-family:system-ui,sans-serif;margin:2rem;color:#222}}table{{border-collapse:collapse}}
td,th{{border-bottom:1px solid #ddd;padding:.5rem .8rem;text-align:left;vertical-align:top}}th{{background:#f4f4f4}}
small{{color:#666}}</style></head><body>
<h1>Bluetti UPS emulator <small>v{__version__}</small></h1>
<table><tr><th>Device</th><th>Status</th><th>Charge</th><th>Runtime</th><th>Load</th><th>Grid</th>
<th>Connected</th><th>Reports</th><th>Exposed as</th></tr>{''.join(rows) or '<tr><td colspan=9>no devices yet</td></tr>'}</table>
<p><a href="api/status">JSON incl. raw registers</a></p></body></html>"""


class WebServer:
    def __init__(self, hub: Hub, host: str, port: int):
        self.hub, self.host, self.port = hub, host, port
        self.server = None

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._client, self.host, self.port)
        log.info("status page on http://%s:%d/", self.host, self.port)

    async def _client(self, reader, writer) -> None:
        try:
            req = await asyncio.wait_for(reader.readline(), 10)
            while (await asyncio.wait_for(reader.readline(), 10)) not in (b"\r\n", b"\n", b""):
                pass
            parts = req.decode("latin-1").split()
            path = (parts[1] if len(parts) > 1 else "/").split("?", 1)[0]
            if path.startswith("/api/status"):
                body, ctype, code = json.dumps(status_json(self.hub), indent=1).encode(), "application/json", "200 OK"
            elif path == "/":
                body, ctype, code = status_html(self.hub).encode(), "text/html; charset=utf-8", "200 OK"
            else:
                body, ctype, code = b"not found", "text/plain", "404 Not Found"
            writer.write(f"HTTP/1.1 {code}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n"
                         f"Connection: close\r\n\r\n".encode() + body)
            await writer.drain()
        except (asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            writer.close()

    async def close(self) -> None:
        if self.server:
            self.server.close()
