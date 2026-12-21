"""End to end: fake device -> proxy -> fake cloud, then NUT and apcupsd over real sockets."""
import asyncio
import socket
import struct
import unittest

from bluetti_ups import config, mqtt
from bluetti_ups.apcnis import ApcNisServer
from bluetti_ups.broker import Broker
from bluetti_ups.hub import Hub
from bluetti_ups.nut import NutServer
from tests.test_units import TOPIC, el30_registers


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class FakeCloud:
    """Minimal broker that records what it receives."""

    def __init__(self):
        self.received: list[mqtt.Packet] = []
        self.writers = []

    async def start(self, port):
        self.server = await asyncio.start_server(self._client, "127.0.0.1", port)

    async def _client(self, r, w):
        self.writers.append(w)
        p = mqtt.StreamParser()
        try:
            while data := await r.read(4096):
                for pkt in p.feed(data):
                    self.received.append(pkt)
                    reply, close = mqtt.local_broker_reply(pkt)
                    if reply:
                        w.write(reply)
                    if pkt.type == mqtt.SUBSCRIBE:  # cloud pushes something down, like a real one would
                        w.write(mqtt.build_publish("SUB/EL30V2/2345000111222", b"\x01\x03\x00\x00", 0))
                    if close:
                        return
        except ConnectionError:
            pass

    async def kill(self):
        self.server.close()
        for w in self.writers:
            w.close()
        await self.server.wait_closed()


class FakeDevice:
    def __init__(self, port, client_id=b"EL30V22345000111222"):
        self.port, self.client_id = port, client_id
        self.parser = mqtt.StreamParser()
        self.got: list[mqtt.Packet] = []
        self.pid = 0

    async def connect(self):
        self.r, self.w = await asyncio.open_connection("127.0.0.1", self.port)
        cid = self.client_id
        body = struct.pack("!H", 4) + b"MQTT" + bytes([4, 0x02]) + struct.pack("!H", 60) + struct.pack("!H", len(cid)) + cid
        self.w.write(bytes([0x10]) + mqtt.encode_length(len(body)) + body)
        t = b"SUB/EL30V2/2345000111222"
        sub = struct.pack("!H", 1) + struct.pack("!H", len(t)) + t + b"\x01"
        self.w.write(bytes([0x82]) + mqtt.encode_length(len(sub)) + sub)
        await self.w.drain()

    async def publish_all(self, payloads):
        for p in payloads:
            self.pid += 1
            self.w.write(mqtt.build_publish(TOPIC, p, qos=1, packet_id=self.pid))
        self.w.write(b"\xc0\x00")  # PINGREQ
        await self.w.drain()

    async def read_for(self, seconds):
        end = asyncio.get_running_loop().time() + seconds
        while (left := end - asyncio.get_running_loop().time()) > 0:
            try:
                data = await asyncio.wait_for(self.r.read(4096), left)
            except asyncio.TimeoutError:
                break
            if not data:
                break
            self.got += self.parser.feed(data)

    def types(self):
        return [p.type for p in self.got]


async def nut_query(port, *lines):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    out = []
    for line in lines:
        w.write((line + "\n").encode())
        await w.drain()
        out.append((await r.readline()).decode().strip())
    w.close()
    return out


async def nis_status(port):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(struct.pack("!H", 6) + b"status")
    await w.drain()
    lines = []
    while True:
        (n,) = struct.unpack("!H", await r.readexactly(2))
        if n == 0:
            break
        lines.append((await r.readexactly(n)).decode())
    w.close()
    return lines


class EndToEnd(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cloud_port, self.dev_port = free_port(), free_port()
        self.nut_port, self.apc_port = free_port(), free_port()
        self.cfg = config.from_dict({
            "broker": {"listen": f"127.0.0.1:{self.dev_port}", "upstream": f"127.0.0.1:{self.cloud_port}",
                       "upstream_fallback_ips": [], "connect_timeout": 1},
            "http": False,
            "devices": [{"name": "el30", "ip": "127.0.0.1", "model": "EL30V2",
                         "nut": {"port": self.nut_port}, "apcupsd": {"port": self.apc_port}}],
        })
        self.hub = Hub(self.cfg)
        self.services = [Broker(self.cfg, self.hub),
                         NutServer(self.hub, "127.0.0.1", self.nut_port, self.hub.entries),
                         ApcNisServer(self.hub, "127.0.0.1", self.apc_port, self.hub.entries[0])]
        for s in self.services:
            await s.start()

    async def asyncTearDown(self):
        for s in self.services:
            await s.close()

    async def test_proxy_then_cloud_loss(self):
        cloud = FakeCloud()
        await cloud.start(self.cloud_port)
        dev = FakeDevice(self.dev_port)
        await dev.connect()
        await dev.publish_all(el30_registers(soc=88, ac_out=90, grid_in=100))
        await dev.read_for(0.5)

        # everything was relayed to the cloud and the cloud's answers came back
        self.assertEqual([p.type for p in cloud.received][:2], [mqtt.CONNECT, mqtt.SUBSCRIBE])
        self.assertEqual(sum(p.type == mqtt.PUBLISH for p in cloud.received), 3)
        self.assertIn(mqtt.CONNACK, dev.types())
        self.assertIn(mqtt.SUBACK, dev.types())
        self.assertIn(mqtt.PUBLISH, dev.types())          # cloud -> device message relayed
        self.assertEqual(dev.types().count(mqtt.PUBACK), 3)
        self.assertEqual(self.hub.entries[0].state.upstream, "cloud")

        self.assertEqual(await nut_query(self.nut_port, "GET VAR ups ups.status", "GET VAR ups battery.charge"),
                         ['VAR ups ups.status "OL CHRG"', 'VAR ups battery.charge "88"'])

        # cloud dies -> session must survive, emulator answers as broker, data keeps updating
        await cloud.kill()
        await asyncio.sleep(0.2)
        dev.got.clear()
        await dev.publish_all(el30_registers(soc=70, volts=0))
        await dev.read_for(3.0)  # cloud probe (connect_timeout) runs before the local takeover
        self.assertEqual(dev.types().count(mqtt.PUBACK), 3)
        self.assertIn(mqtt.PINGRESP, dev.types())
        self.assertEqual(self.hub.entries[0].state.upstream, "local")

        self.assertEqual(await nut_query(self.nut_port, "GET VAR ups ups.status"), ['VAR ups ups.status "OB DISCHRG"'])
        lines = await nis_status(self.apc_port)
        self.assertIn("STATUS   : ONBATT\n", lines)
        self.assertIn("BCHARGE  : 70.0 Percent\n", lines)
        dev.w.close()

    async def test_cloud_drops_session_but_stays_up(self):
        """Seen live: cloud closes the old session on client takeover -> mirror it, don't go local."""
        cloud = FakeCloud()
        await cloud.start(self.cloud_port)
        dev = FakeDevice(self.dev_port)
        await dev.connect()
        await dev.publish_all(el30_registers())
        await dev.read_for(0.3)
        for w in cloud.writers:
            w.close()
        data = await asyncio.wait_for(dev.r.read(4096), 5)
        self.assertEqual(data, b"")  # device connection closed, so it reconnects through the proxy
        self.assertNotEqual(self.hub.entries[0].state.upstream, "local")
        await cloud.kill()

    async def _reconnect(self, client_id, probe):
        """The device opens a new session while the old one is still open; the cloud then drops the old one.

        The old session must end instead of living on as a local broker."""
        broker = self.services[0]
        cloud = FakeCloud()
        await cloud.start(self.cloud_port)
        old_dev, new_dev = FakeDevice(self.dev_port), FakeDevice(self.dev_port, client_id)
        await old_dev.connect()
        await old_dev.publish_all(el30_registers())
        await old_dev.read_for(0.3)
        old = broker.sessions_by_entry[id(self.hub.entries[0])]
        await new_dev.connect()
        await new_dev.read_for(0.3)

        async def cloud_reachable():
            await probe(new_dev)
            return False  # e.g. the probe timed out

        broker.cloud_reachable = cloud_reachable
        cloud.writers[0].close()
        try:
            await asyncio.wait_for(old.closed.wait(), 2)
        except asyncio.TimeoutError:
            self.fail("superseded session was kept open")
        finally:
            await new_dev.publish_all(el30_registers())
            await new_dev.read_for(0.3)
            await cloud.kill()
            old_dev.w.close()
            new_dev.w.close()
        self.assertFalse(old.local)

    async def test_reconnect_before_first_publish(self):
        # the new session has only sent CONNECT: it is recognised by its MQTT client id
        async def probe(_dev):
            pass
        await self._reconnect(b"EL30V22345000111222", probe)

    async def test_reconnect_while_probing_cloud(self):
        # other client id, but it publishes for the same device while the old session probes the cloud
        async def probe(dev):
            await dev.publish_all(el30_registers())
            await dev.read_for(0.3)
        await self._reconnect(b"other", probe)

    async def test_old_session_end_keeps_new_state(self):
        broker, entry = self.services[0], self.hub.entries[0]
        cloud = FakeCloud()
        await cloud.start(self.cloud_port)
        old_dev, new_dev = FakeDevice(self.dev_port), FakeDevice(self.dev_port)
        for dev in (old_dev, new_dev):
            await dev.connect()
            await dev.publish_all(el30_registers())
            await dev.read_for(0.3)
        old_dev.w.close()
        await asyncio.sleep(0.2)
        self.assertEqual((entry.state.connected, entry.state.upstream), (True, "cloud"))
        new_dev.w.close()  # the last session does reset it
        await asyncio.sleep(0.2)
        self.assertEqual((entry.state.connected, entry.state.upstream), (False, "-"))
        self.assertEqual((broker.sessions_by_entry, broker.sessions_by_client), ({}, {}))
        await cloud.kill()

    async def test_cloud_unreachable_from_start(self):
        dev = FakeDevice(self.dev_port)  # nothing listens on cloud_port
        await dev.connect()
        await dev.publish_all(el30_registers(soc=55))
        await dev.read_for(2.0)
        self.assertEqual(dev.types()[:2], [mqtt.CONNACK, mqtt.SUBACK])
        self.assertEqual(dev.types().count(mqtt.PUBACK), 3)
        self.assertEqual(await nut_query(self.nut_port, "GET VAR ups battery.charge"), ['VAR ups battery.charge "55"'])
        dev.w.close()


if __name__ == "__main__":
    unittest.main()
