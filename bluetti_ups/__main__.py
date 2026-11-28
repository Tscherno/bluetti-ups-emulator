"""Entry point: python -m bluetti_ups [-c config.yaml]"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal

from . import __version__, config
from .apcnis import ApcNisServer
from .broker import Broker
from .hub import Hub
from .nut import NutServer
from .snmp import SnmpAgent
from .web import WebServer

log = logging.getLogger("bluetti_ups")


async def run(cfg: config.Config) -> None:
    hub = Hub(cfg)
    services = [Broker(cfg, hub)]

    nut_ports: dict[int, list] = {}
    for e in hub.entries:
        if e.config and e.config.nut.port:
            nut_ports.setdefault(e.config.nut.port, []).append(e)
        if e.config and e.config.apcupsd.port:
            services.append(ApcNisServer(hub, cfg.apc_bind, e.config.apcupsd.port, e))
        if e.config and e.config.snmp.port:
            services.append(SnmpAgent(hub, cfg.snmp_bind, e.config.snmp.port, e, e.config.snmp.community))
    for port, entries in nut_ports.items():
        services.append(NutServer(hub, cfg.nut_bind, port, entries))
    if cfg.http_port:
        services.append(WebServer(hub, cfg.http_host, cfg.http_port))

    for s in services:
        await s.start()
    if not cfg.devices:
        log.warning("no devices configured - collecting data only; see the status page for serials")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):  # Windows
            pass
    await stop.wait()
    for s in services:
        await s.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="Expose BLUETTI power stations as network UPS (NUT / apcupsd)")
    ap.add_argument("-c", "--config", default=os.environ.get("BLUETTI_UPS_CONFIG", "config.yaml"))
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--ha-addon", action="store_true",
                    help="Home Assistant add-on: read /config/config.yaml if present, else /data/options.json")
    args = ap.parse_args()
    if args.ha_addon:
        cfg, source = config.load_ha_addon()
    else:
        cfg, source = config.load(args.config), args.config
    logging.basicConfig(level=logging.DEBUG if args.verbose else getattr(logging, cfg.log_level, logging.INFO),
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    log.info("bluetti-ups-emulator %s starting (config: %s)", __version__, source)
    try:
        asyncio.run(run(cfg))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
