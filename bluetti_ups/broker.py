"""TCP 18760 endpoint the Bluetti devices connect to.

proxy mode: every byte is relayed unchanged to the real Bluetti broker (the app keeps working);
            a copy of the stream is parsed to read the register reports.
local mode: we act as a minimal broker ourselves (CONNACK/SUBACK/PUBACK/PINGRESP only).

In proxy mode with fallback_to_local, a lost or unreachable cloud does not interrupt the
device session: we take over the broker role on the fly, keep collecting data, and hand the
device back to the cloud (by closing the session so it reconnects) once the cloud is
reachable again and - optionally - the grid is back.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import struct
import time

from . import dns, mqtt
from .config import Config
from .hub import Entry, Hub

log = logging.getLogger(__name__)


class Session:
    def __init__(self, broker: "Broker", reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.b = broker
        self.cfg: Config = broker.cfg
        self.dev_r, self.dev_w = reader, writer
        peer = writer.get_extra_info("peername") or ("?", 0)
        self.peer_ip = peer[0]
        self.up_r: asyncio.StreamReader | None = None
        self.up_w: asyncio.StreamWriter | None = None
        self.local = False
        self.local_since = 0.0
        self.upstream_lost = False
        self.pending: list[mqtt.Packet] = []
        self.entry: Entry | None = None
        self.parse_up = mqtt.StreamParser()      # device -> broker
        self.parse_down = mqtt.StreamParser()    # broker -> device
        self.parse_ok = True
        self.closed = asyncio.Event()
        self.started = time.time()
        self.client_id: str | None = None

    @property
    def name(self) -> str:
        return self.b.hub.label(self.entry) if self.entry else self.peer_ip

    # ------------------------------------------------------------------ lifecycle
    async def run(self) -> None:
        bc = self.cfg.broker
        if bc.mode == "proxy":
            await self._connect_upstream()
            if self.up_w is None:
                if not bc.fallback_to_local:
                    log.error("%s: cloud unreachable and fallback disabled - dropping device", self.peer_ip)
                    return await self._close()
                self._go_local("cloud unreachable at connect")
        else:
            self.local = True
        log.info("%s connected (%s)", self.peer_ip, "local broker" if self.local else "proxy -> cloud")
        tasks = [asyncio.create_task(self._pump_device())]
        if self.up_r:
            tasks.append(asyncio.create_task(self._pump_upstream()))
        tasks.append(asyncio.create_task(self._cloud_watch()))
        await self.closed.wait()
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(BaseException):
                await t
        if self._owns_entry():
            self.entry.state.connected = False
            self.entry.state.upstream = "-"
            del self.b.sessions_by_entry[id(self.entry)]
        if self.client_id and self.b.sessions_by_client.get(self.client_id) is self:
            del self.b.sessions_by_client[self.client_id]
        log.info("%s disconnected after %.0fs", self.name, time.time() - self.started)

    def _owns_entry(self) -> bool:
        """True while this is the latest session of its device, so its state is ours to update."""
        return self.entry is not None and self.b.sessions_by_entry.get(id(self.entry)) is self

    def _superseded(self) -> bool:
        """The device has opened a newer session. The client id tells right from its CONNECT, the entry
        only once it has published something."""
        return (self.entry is not None and self.b.sessions_by_entry.get(id(self.entry)) not in (None, self)
                or bool(self.client_id) and self.b.sessions_by_client.get(self.client_id) not in (None, self))

    async def _connect_upstream(self) -> bool:
        bc = self.cfg.broker
        ips = await dns.resolve(bc.upstream_host, bc.dns_servers, bc.upstream_fallback_ips)
        for ip in ips:
            try:
                self.up_r, self.up_w = await asyncio.wait_for(
                    asyncio.open_connection(ip, bc.upstream_port), timeout=bc.connect_timeout)
                log.debug("upstream %s:%d connected for %s", ip, bc.upstream_port, self.peer_ip)
                return True
            except (OSError, asyncio.TimeoutError) as exc:
                log.warning("upstream %s:%d failed: %s", ip, bc.upstream_port, exc)
        self.up_r = self.up_w = None
        return False

    def _go_local(self, why: str) -> None:
        if self.local:
            return
        self.local = True
        self.local_since = time.time()
        if self.up_w:
            self.up_w.close()
        self.up_r = self.up_w = None
        if self._owns_entry():
            self.entry.state.upstream = "local"
        log.warning("%s: %s - acting as local broker, data keeps flowing", self.name, why)

    async def _close(self) -> None:
        for w in (self.dev_w, self.up_w):
            if w:
                with contextlib.suppress(Exception):
                    w.close()
        self.closed.set()

    # ------------------------------------------------------------------ pumps
    async def _pump_device(self) -> None:
        try:
            while True:
                data = await self.dev_r.read(65536)
                if not data:
                    break
                if not self.local and self.up_w and not self.upstream_lost:
                    try:
                        self.up_w.write(data)
                        await self.up_w.drain()
                    except (ConnectionError, OSError) as exc:
                        if not self.cfg.broker.fallback_to_local:
                            break
                        self._go_local(f"cloud write failed ({exc})")
                await self._inspect_up(data)
        except (ConnectionError, OSError):
            pass
        finally:
            await self._close()

    async def _pump_upstream(self) -> None:
        reason = "cloud closed the connection"
        try:
            assert self.up_r is not None
            while True:
                data = await self.up_r.read(65536)
                if not data:
                    break
                if self.local:
                    return
                self.dev_w.write(data)
                await self.dev_w.drain()
                self._inspect_down(data)
        except (ConnectionError, OSError) as exc:
            reason = f"cloud connection error ({exc})"
        if self.closed.is_set() or self.local:
            return
        # The cloud drops the old session when the device opens a new one (MQTT client takeover), and
        # it may drop clients for its own reasons. Mirror that while the cloud is up; only take over
        # as local broker when the cloud is really unreachable.
        newer = self._superseded()
        if newer or not self.parse_ok or not self.cfg.broker.fallback_to_local:
            log.info("%s: %s - closing device session%s", self.name, reason, " (superseded)" if newer else "")
            return await self._close()
        self.upstream_lost = True
        if await self.b.cloud_reachable():
            log.info("%s: %s, cloud still reachable - closing so the device reconnects", self.name, reason)
            return await self._close()
        if self._superseded():  # the probe can take seconds, the device may have reconnected meanwhile
            log.info("%s: %s - closing device session (superseded)", self.name, reason)
            return await self._close()
        self._go_local(reason)
        # answer what the device sent while we were deciding
        pending, self.pending = self.pending, []
        for pkt in pending:
            if not await self._reply_local(pkt):
                return

    async def _reply_local(self, pkt: mqtt.Packet) -> bool:
        reply, close = mqtt.local_broker_reply(pkt)
        if reply:
            self.dev_w.write(reply)
            await self.dev_w.drain()
        if close:
            await self._close()
            return False
        return True

    async def _inspect_up(self, data: bytes) -> None:
        if not self.parse_ok:
            if self.local:  # cannot act as broker without understanding the stream
                await self._close()
            return
        try:
            packets = self.parse_up.feed(data)
        except mqtt.MqttError as exc:
            self.parse_ok = False
            log.warning("%s: not MQTT (%s) - relaying blindly, no data extraction", self.name, exc)
            return
        for pkt in packets:
            if pkt.type == mqtt.CONNECT:
                self.client_id = pkt.extra.get("client_id")
                if self.client_id:
                    self.b.sessions_by_client[self.client_id] = self
                log.debug("%s CONNECT client_id=%s user=%s", self.peer_ip, self.client_id,
                          pkt.extra.get("username"))
            elif pkt.type == mqtt.PUBLISH and pkt.topic is not None:
                self._bind(self.b.hub.on_publish(self.entry, self.peer_ip, pkt.topic, pkt.payload or b"", "up"))
            elif pkt.type == mqtt.SUBSCRIBE:
                log.debug("%s SUBSCRIBE %s", self.name, pkt.extra.get("topics"))
            if self.local:
                if not await self._reply_local(pkt):
                    return
            elif self.upstream_lost:
                self.pending.append(pkt)

    def _inspect_down(self, data: bytes) -> None:
        if not self.parse_ok:
            return
        try:
            for pkt in self.parse_down.feed(data):
                if pkt.type == mqtt.VENDOR and pkt.extra.get("kind") == 1 and len(pkt.body) == 4:
                    offset = struct.unpack("!I", pkt.body)[0] - int(time.time())
                    offset = round(offset / 1800) * 1800  # timezone-like offsets only
                    if offset != mqtt.vendor_time_offset:
                        log.info("learned vendor time offset from cloud: %+d h", offset // 3600)
                        mqtt.vendor_time_offset = offset
                if pkt.type == mqtt.PUBLISH and pkt.topic is not None:
                    self.b.hub.on_publish(self.entry, self.peer_ip, pkt.topic, pkt.payload or b"", "down")
        except mqtt.MqttError:
            pass  # downstream parsing is informational only

    def _bind(self, entry: Entry | None) -> None:
        if entry is None or entry is self.entry:
            return
        self.entry = entry
        entry.state.connected = True
        entry.state.upstream = "local" if self.local else "cloud"
        self.b.sessions_by_entry[id(entry)] = self

    # ------------------------------------------------------------------ cloud return
    async def _cloud_watch(self) -> None:
        """While in local fallback (proxy mode only), probe the cloud and hand the device back."""
        bc = self.cfg.broker
        if bc.mode != "proxy":
            return
        last_check = 0.0
        while not self.closed.is_set():
            await asyncio.sleep(5)
            now = time.time()
            if not self.local or now - max(self.local_since, last_check) < bc.cloud_retry_seconds:
                continue
            last_check = now
            if bc.reconnect_only_when_online and self.entry and self.entry.config:
                snap = self.b.hub.snapshot(self.entry)
                if snap.on_battery and not snap.stale:
                    log.info("%s: cloud check skipped - on battery, keeping local session", self.name)
                    continue
            if await self.b.cloud_reachable():
                log.info("%s: cloud reachable again - closing session so the device reconnects via proxy",
                         self.name)
                await self._close()
                return


class Broker:
    def __init__(self, cfg: Config, hub: Hub):
        self.cfg, self.hub = cfg, hub
        self.sessions_by_entry: dict[int, Session] = {}   # latest session per device
        self.sessions_by_client: dict[str, Session] = {}  # latest session per MQTT client id
        self.servers: list[asyncio.base_events.Server] = []

    async def start(self) -> None:
        bc = self.cfg.broker
        self.servers.append(await asyncio.start_server(self._accept, bc.listen_host, bc.listen_port))
        log.info("device endpoint on %s:%d (mode=%s, upstream=%s:%d)", bc.listen_host, bc.listen_port, bc.mode,
                 bc.upstream_host, bc.upstream_port)
        for port in bc.passthrough_ports:
            self.servers.append(await asyncio.start_server(
                lambda r, w, p=port: self._passthrough(r, w, p), bc.listen_host, port))
            log.info("TCP passthrough on %s:%d -> %s:%d", bc.listen_host, port, bc.upstream_host, port)

    async def _accept(self, reader, writer) -> None:
        await Session(self, reader, writer).run()

    async def cloud_reachable(self) -> bool:
        bc = self.cfg.broker
        for ip in await dns.resolve(bc.upstream_host, bc.dns_servers, bc.upstream_fallback_ips):
            try:
                _, w = await asyncio.wait_for(asyncio.open_connection(ip, bc.upstream_port), bc.connect_timeout)
                w.close()
                return True
            except (OSError, asyncio.TimeoutError):
                continue
        return False

    async def _passthrough(self, reader, writer, port: int) -> None:
        bc = self.cfg.broker
        ips = await dns.resolve(bc.upstream_host, bc.dns_servers, bc.upstream_fallback_ips)
        if not ips:
            writer.close()
            return
        try:
            ur, uw = await asyncio.wait_for(asyncio.open_connection(ips[0], port), bc.connect_timeout)
        except (OSError, asyncio.TimeoutError):
            writer.close()
            return

        async def pipe(r, w):
            try:
                while data := await r.read(65536):
                    w.write(data)
                    await w.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                with contextlib.suppress(Exception):
                    w.close()

        await asyncio.gather(pipe(reader, uw), pipe(ur, writer))

    async def close(self) -> None:
        for s in self.servers:
            s.close()
