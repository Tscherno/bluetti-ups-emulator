import asyncio
import socket
import unittest

from bluetti_ups import config
from bluetti_ups.hub import Hub
from bluetti_ups.snmp import (GET, GETBULK, GETNEXT, INTEGER, NO_SUCH_OBJECT, OCTET_STRING, OID, SET, UPS,
                              SnmpAgent, build_request, dec_oid, enc_int, enc_oid, parse_oid, parse_response)
from tests.test_units import el30_registers, feed

BATT_STATUS = UPS + (1, 2, 1, 0)
CHARGE = UPS + (1, 2, 4, 0)
MINUTES = UPS + (1, 2, 3, 0)
OUT_SOURCE = UPS + (1, 4, 1, 0)
MFR = UPS + (1, 1, 1, 0)


def make(**snmp):
    dev = {"name": "el30", "ip": "10.0.0.5", "model": "EL30V2", "snmp": {"port": 1161, **snmp}}
    hub = Hub(config.from_dict({"devices": [dev]}))
    return hub, SnmpAgent(hub, "127.0.0.1", 0, hub.entries[0], hub.entries[0].config.snmp.community)


def ask(agent, pdu, oids, **kw):
    reply = agent.handle(build_request(pdu, oids, **kw))
    return None if reply is None else parse_response(reply)


class BerTests(unittest.TestCase):
    def test_oid_roundtrip(self):
        for o in [(1, 3, 6, 1, 2, 1, 33, 1, 2, 4, 0), (1, 3, 6, 1, 4, 1, 318, 1, 1, 1), (2, 999, 16384)]:
            self.assertEqual(dec_oid(enc_oid(o)[2:]), o)

    def test_int_encoding(self):
        self.assertEqual(enc_int(0), b"\x02\x01\x00")
        self.assertEqual(enc_int(127), b"\x02\x01\x7f")
        self.assertEqual(enc_int(128), b"\x02\x02\x00\x80")
        self.assertEqual(enc_int(-1), b"\x02\x01\xff")
        self.assertEqual(enc_int(3000000000, 0x41), b"\x41\x05\x00\xb2\xd0\x5e\x00")


class AgentTests(unittest.TestCase):
    def test_get_online(self):
        hub, agent = make()
        feed(hub, el30_registers(soc=88))
        err, vbs = ask(agent, GET, [CHARGE, OUT_SOURCE, BATT_STATUS, MFR])
        self.assertEqual(err, 0)
        self.assertEqual([v for _, _, v in vbs], [88, 3, 2, "BLUETTI"])

    def test_on_battery_and_low(self):
        hub, agent = make()
        feed(hub, el30_registers(soc=10, volts=0, ac_out=100))
        _, vbs = ask(agent, GET, [OUT_SOURCE, BATT_STATUS, UPS + (1, 6, 1, 0), UPS + (1, 6, 2, 1, 2, 1)])
        self.assertEqual(vbs[0][2], 5)               # output source: battery
        self.assertEqual(vbs[1][2], 3)               # batteryLow
        self.assertEqual(vbs[2][2], 2)               # two alarms
        self.assertEqual(vbs[3][2], UPS + (1, 6, 3, 2))  # upsAlarmOnBattery

    def test_no_data_yet(self):
        _, agent = make()
        _, vbs = ask(agent, GET, [BATT_STATUS, CHARGE])
        self.assertEqual(vbs[0][2], 1)               # unknown
        self.assertEqual(vbs[1][1], NO_SUCH_OBJECT)

    def test_v1_missing_is_error(self):
        _, agent = make()
        err, _ = ask(agent, GET, [CHARGE], version=0)
        self.assertEqual(err, 2)

    def test_walk(self):
        hub, agent = make()
        feed(hub, el30_registers())
        oid, seen = (1, 3, 6, 1, 2, 1, 33), []
        for _ in range(100):
            _, vbs = ask(agent, GETNEXT, [oid])
            nxt, tag, _ = vbs[0]
            if tag == 0x82 or nxt[:7] != UPS:
                break
            seen.append(nxt)
            oid = nxt
        self.assertEqual(seen, sorted(seen))
        self.assertIn(CHARGE, seen)
        self.assertIn(UPS + (1, 9, 7, 0), seen)

    def test_bulk(self):
        hub, agent = make()
        feed(hub, el30_registers())
        _, vbs = ask(agent, GETBULK, [UPS + (1, 2)], p1=0, p2=5)
        self.assertEqual(len(vbs), 5)
        self.assertEqual(vbs[0][0], BATT_STATUS)

    def test_wrong_community_ignored(self):
        _, agent = make(community="geheim")
        self.assertIsNone(ask(agent, GET, [MFR], community="public"))
        self.assertEqual(ask(agent, GET, [MFR], community="geheim")[1][0][2], "BLUETTI")

    def test_set_rejected(self):
        _, agent = make()
        self.assertEqual(ask(agent, SET, [MFR])[0], 17)

    def test_sysobjectid(self):
        _, agent = make()
        _, vbs = ask(agent, GET, [parse_oid("1.3.6.1.2.1.1.2.0")])
        self.assertEqual((vbs[0][1], vbs[0][2]), (OID, UPS))


class UdpTest(unittest.IsolatedAsyncioTestCase):
    async def test_udp_roundtrip(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        hub = Hub(config.from_dict({"devices": [{"name": "el30", "ip": "10.0.0.5", "model": "EL30V2"}]}))
        feed(hub, el30_registers(soc=66))
        agent = SnmpAgent(hub, "127.0.0.1", port, hub.entries[0])
        await agent.start()
        try:
            loop = asyncio.get_running_loop()
            fut = loop.create_future()

            class P(asyncio.DatagramProtocol):
                def datagram_received(self, data, addr):
                    fut.set_result(data)

            tr, _ = await loop.create_datagram_endpoint(P, remote_addr=("127.0.0.1", port))
            tr.sendto(build_request(GET, [CHARGE, UPS + (1, 1, 2, 0)]))
            err, vbs = parse_response(await asyncio.wait_for(fut, 3))
            tr.close()
            self.assertEqual(err, 0)
            self.assertEqual((vbs[0][1], vbs[0][2]), (INTEGER, 66))
            self.assertEqual((vbs[1][1], vbs[1][2]), (OCTET_STRING, "EL30V2"))
        finally:
            await agent.close()


if __name__ == "__main__":
    unittest.main()
