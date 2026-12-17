import struct
import time
import unittest

from bluetti_ups import config, mqtt
from bluetti_ups.apcnis import ApcNisServer, status_lines
from bluetti_ups.bluetti import (DecodeError, crc16_modbus, decode_ascii_swapped, decode_event, decode_read_response,
                                 decode_report, encode_event, encode_read_response, encode_report)
from bluetti_ups.hub import Hub
from bluetti_ups.nut import NutServer

TOPIC = "PUB/EL30V2/2345000111222"


def el30_registers(soc=80, ac_out=120, dc_out=0, grid_in=0, volts=2300, pv=0):
    """Block 100..149 plus 1314 and 2011 like the real device would report."""
    regs = [0] * 50
    regs[2] = soc
    regs[40] = dc_out
    regs[42] = ac_out
    regs[44] = pv
    regs[46] = grid_in
    model = b"EL30V2\x00\x00\x00\x00\x00\x00"
    for i in range(6):
        regs[10 + i] = struct.unpack("<H", model[2 * i:2 * i + 2])[0]
    return [encode_report(100, regs, cycle=1), encode_report(1314, [volts]), encode_report(2011, [1, 0])]


def make_hub(**dev_overrides):
    dev = {"name": "el30", "ip": "10.0.0.5", "model": "EL30V2", "nut": {"port": 13493}, "apcupsd": {"port": 13551}}
    dev.update(dev_overrides)
    return Hub(config.from_dict({"devices": [dev]}))


def feed(hub, payloads, ip="10.0.0.5"):
    entry = None
    for p in payloads:
        entry = hub.on_publish(entry, ip, TOPIC, p)
    return entry


class DecodeTests(unittest.TestCase):
    def test_roundtrip(self):
        b = decode_report(encode_report(1314, [2301, 7], cycle=42))
        self.assertEqual((b.start, b.values, b.cycle), (1314, [2301, 7], 42))

    def test_crc_error(self):
        p = bytearray(encode_report(100, [1, 2, 3]))
        p[-1] ^= 0xFF
        with self.assertRaises(DecodeError):
            decode_report(bytes(p))

    def test_bad_length(self):
        with self.assertRaises(DecodeError):
            decode_report(encode_report(100, [1, 2])[:-1])

    def test_model_string(self):
        words = [struct.unpack("<H", b"EL30V2\x00\x00"[i:i + 2])[0] for i in (0, 2, 4, 6)]
        self.assertEqual(decode_ascii_swapped(words), "EL30V2")


class MqttTests(unittest.TestCase):
    def test_split_stream(self):
        raw = mqtt.build_publish(TOPIC, b"\x01\x02" * 200, qos=1, packet_id=7) + mqtt.pingresp()
        p = mqtt.StreamParser()
        out = []
        for i in range(0, len(raw), 13):
            out += p.feed(raw[i:i + 13])
        self.assertEqual([x.type for x in out], [mqtt.PUBLISH, mqtt.PINGRESP])
        self.assertEqual((out[0].topic, out[0].packet_id, len(out[0].payload)), (TOPIC, 7, 400))
        self.assertEqual(mqtt.local_broker_reply(out[0])[0], b"\x40\x02\x00\x07")

    def test_connect(self):
        body = (struct.pack("!H", 4) + b"MQTT" + bytes([4, 0x82]) + struct.pack("!H", 60)
                + struct.pack("!H", 3) + b"abc" + struct.pack("!H", 1) + b"u" + struct.pack("!H", 1) + b"p")
        pkt = mqtt.StreamParser().feed(bytes([0x10]) + mqtt.encode_length(len(body)) + body)[0]
        self.assertEqual(pkt.extra["client_id"], "abc")
        self.assertEqual(pkt.extra["username"], "u")
        self.assertEqual(mqtt.local_broker_reply(pkt)[0], mqtt.connack())


class UpsModelTests(unittest.TestCase):
    def test_online(self):
        hub = make_hub()
        e = feed(hub, el30_registers(soc=90, ac_out=60, grid_in=70))
        s = hub.snapshot(e)
        self.assertFalse(s.stale)
        self.assertEqual(s.nut_status, "OL CHRG")
        self.assertEqual(s.charge, 90)
        self.assertAlmostEqual(s.load_pct, 10.0)
        # 288 Wh * 0.9 * 0.9 / 60 W = 3.888 h
        self.assertAlmostEqual(s.runtime_s, 288 * 0.9 * 0.9 / 60 * 3600, places=0)

    def test_on_battery_and_low(self):
        hub = make_hub()
        e = feed(hub, el30_registers(soc=50, volts=0))
        self.assertEqual(hub.snapshot(e).nut_status, "OB DISCHRG")
        self.assertEqual(e.tracker.transfers, 1)
        feed(hub, el30_registers(soc=15, volts=0))
        self.assertEqual(hub.snapshot(e).nut_status, "OB DISCHRG LB")
        feed(hub, el30_registers(soc=15, volts=2290))
        s = hub.snapshot(e)
        self.assertEqual(s.nut_status, "OL")
        self.assertEqual(s.transfers, 1)

    def test_low_by_runtime(self):
        hub = make_hub()
        e = feed(hub, el30_registers(soc=60, volts=0, ac_out=2000))  # 155 Wh / 2000 W = 4.7 min
        self.assertIn("LB", hub.snapshot(e).nut_status)

    def test_stale(self):
        hub = make_hub()
        e = feed(hub, el30_registers())
        e.state.last_report = time.time() - 1000
        self.assertTrue(hub.snapshot(e).stale)

    def test_match_by_serial(self):
        hub = make_hub(ip=None, serial="2345000111222")
        e = feed(hub, el30_registers(), ip="192.168.9.9")
        self.assertEqual(e.config.name, "el30")

    def test_unconfigured(self):
        hub = make_hub()
        e = feed(hub, el30_registers(), ip="10.9.9.9")
        self.assertIsNone(e.config)
        self.assertEqual(len(hub.entries), 2)


class ObservedFormatTests(unittest.TestCase):
    """Payloads exactly as captured from the EL100V2 on 2026-11-28."""

    def test_read_response(self):
        p = bytes.fromhex("01f80f00010000c00000010320" + "00" * 32)
        body = p[10:]
        p = p + struct.pack("<H", __import__("bluetti_ups.bluetti", fromlist=["x"]).crc16_modbus(body))
        b = decode_read_response(p)
        self.assertEqual((b.start, len(b.values)), (1, 16))

    def test_event(self):
        p = bytes.fromhex("01f80200000000c000000149") + b'"ac_sw=1,dc_sw=1,pv_sw=0,grid_sw=0"' + bytes.fromhex("ad3a")
        self.assertEqual(decode_event(p)["grid_sw"], "0")
        self.assertEqual(decode_event(encode_event({"soc": 99}))["soc"], "99")

    def test_event_switches_to_battery_immediately(self):
        hub = make_hub()
        e = feed(hub, el30_registers(soc=90))
        self.assertEqual(hub.snapshot(e).nut_status, "OL")
        time.sleep(0.01)
        hub.on_publish(e, "10.0.0.5", TOPIC, encode_event({"ac_sw": 1, "grid_sw": 0}))
        self.assertTrue(hub.snapshot(e).on_battery)
        time.sleep(0.01)
        hub.on_publish(e, "10.0.0.5", TOPIC, encode_event({"grid_sw": 1}))
        self.assertFalse(hub.snapshot(e).on_battery)
        time.sleep(0.01)
        feed(hub, el30_registers(volts=0))          # newer register report wins again
        self.assertTrue(hub.snapshot(e).on_battery)

    def test_poll_response_updates_registers(self):
        hub = make_hub()
        e = feed(hub, el30_registers(soc=90))
        hub.on_publish(e, "10.0.0.5", TOPIC, encode_read_response(100, [1650, 12, 42]))
        self.assertEqual(hub.snapshot(e).charge, 42)
        self.assertAlmostEqual(hub.snapshot(e).battery_voltage, 16.5)
        self.assertEqual(e.state.polls, 1)

    def test_vendor_prelude(self):
        p = mqtt.StreamParser()
        frames = p.feed(b"\x00\x01\x00\x03abc" + mqtt.pingresp() + b"\x00\x02\x00\x0eEL30V2&1234567")
        self.assertEqual([f.type for f in frames], [mqtt.VENDOR, mqtt.PINGRESP, mqtt.VENDOR])
        reply = mqtt.local_broker_reply(frames[0])[0]
        self.assertEqual(reply[:4], b"\x00\x01\x00\x04")
        self.assertAlmostEqual(struct.unpack("!I", reply[4:])[0], time.time() - 8 * 3600, delta=5)
        self.assertEqual(mqtt.local_broker_reply(frames[2])[0], b"\x00\x02\x00\x01\x01")


def age(entry, seconds):
    """Pretend the last data arrived `seconds` ago."""
    st = entry.state
    st.last_report -= seconds
    st.reg_time = {k: v - seconds for k, v in st.reg_time.items()}
    st.events = {k: (v, t - seconds) for k, (v, t) in st.events.items()}
    entry.tracker.last_good_time -= seconds


class StaleHandlingTests(unittest.TestCase):
    def test_hold_online(self):
        hub = make_hub()
        e = feed(hub, el30_registers(soc=80))
        hub.snapshot(e)
        age(e, 600)
        s = hub.snapshot(e)
        self.assertTrue(s.estimated)
        self.assertEqual(s.nut_status, "OL")
        srv = NutServer(hub, "127.0.0.1", 0, hub.entries)
        self.assertEqual(srv.handle("GET VAR ups ups.status", {"user": None, "password": None, "login": None})[0],
                         'VAR ups ups.status "OL"\n')
        text = "".join(status_lines(s, "el30", "h"))
        self.assertIn("STATUS   : ONLINE COMMLOST\n", text)
        self.assertIn("STATFLAG : 0x05000008\n", text)   # no commlost bit -> apcupsd slave stays calm

    def test_hold_on_battery_extrapolates(self):
        hub = make_hub()
        e = feed(hub, el30_registers(soc=50, volts=0, ac_out=100))
        self.assertEqual(hub.snapshot(e).nut_status, "OB DISCHRG")
        age(e, 600)  # 10 min, 100 W -> 18.5 Wh -> -6.4 %
        s = hub.snapshot(e)
        self.assertTrue(s.on_battery and s.estimated)
        self.assertAlmostEqual(s.charge, 50 - 100 * (600 / 3600) / 0.9 / 288 * 100, places=3)
        self.assertFalse(s.low_battery)
        age(e, 3600)  # one more hour -> empty by estimate
        self.assertIn("LB", hub.snapshot(e).nut_status)
        self.assertEqual(e.tracker.transfers, 1)

    def test_strict_on_battery_forces_lb(self):
        hub = make_hub(stale_mode="strict")
        e = feed(hub, el30_registers(soc=90, volts=0))
        hub.snapshot(e)
        age(e, 600)
        self.assertEqual(hub.snapshot(e).nut_status, "OB DISCHRG LB")

    def test_strict_online_is_stale(self):
        hub = make_hub(stale_mode="strict")
        e = feed(hub, el30_registers(soc=90))
        hub.snapshot(e)
        age(e, 600)
        s = hub.snapshot(e)
        self.assertTrue(s.stale and not s.estimated)

    def test_state_file_roundtrip(self):
        import os
        import tempfile
        path = os.path.join(tempfile.mkdtemp(), "state.json")
        dev = {"name": "el30", "ip": "10.0.0.5", "model": "EL30V2", "nut": {"port": 13493}}
        hub = Hub(config.from_dict({"state_file": path, "devices": [dev]}))
        e = feed(hub, el30_registers(soc=42, volts=0, ac_out=50))
        hub.snapshot(e)
        self.assertTrue(os.path.exists(path))
        hub2 = Hub(config.from_dict({"state_file": path, "devices": [dev]}))
        s = hub2.snapshot(hub2.entries[0])   # no live data yet after "restart"
        self.assertTrue(s.estimated and s.on_battery)
        self.assertAlmostEqual(s.charge, 42, delta=0.5)
        self.assertEqual(hub2.entries[0].tracker.transfers, 1)


class SettingsCheckTests(unittest.TestCase):
    def test_all_fine(self):
        hub = make_hub()
        e = feed(hub, el30_registers() + [encode_report(2011, [1, 1, 0, 0, 4, 5, 0, 4, 10])])
        s = hub.snapshot(e)
        self.assertEqual(s.warnings, [])
        self.assertIsNone(s.alarm_text)

    def test_ac_off_and_eco(self):
        hub = make_hub()
        e = feed(hub, el30_registers() + [encode_report(2011, [0, 1, 0, 0, 4, 5, 1, 2, 30])])
        s = hub.snapshot(e)
        self.assertEqual(len(s.warnings), 2)
        self.assertIn("AC output is OFF", s.warnings[0])
        self.assertIn("after 2 h below 30 W", s.warnings[1])
        self.assertEqual(e.warnings, s.warnings)          # hub remembered (and logged) them
        srv = NutServer(hub, "127.0.0.1", 0, hub.entries)
        reply = srv.handle("GET VAR ups ups.alarm", {"user": None, "password": None, "login": None})[0]
        self.assertTrue(reply.startswith('VAR ups ups.alarm "AC output is OFF - connected devices'))
        self.assertIn('ups.status "OL"', srv.handle("GET VAR ups ups.status", {"user": None, "password": None,
                                                                                "login": None})[0])

    def test_can_be_disabled(self):
        hub = make_hub(settings_check=False)
        e = feed(hub, el30_registers() + [encode_report(2011, [0])])
        self.assertEqual(hub.snapshot(e).warnings, [])


class NutTests(unittest.TestCase):
    def setUp(self):
        self.hub = make_hub()
        self.srv = NutServer(self.hub, "127.0.0.1", 0, self.hub.entries)
        self.sess = {"user": None, "password": None, "login": None}

    def q(self, line):
        return self.srv.handle(line, self.sess)[0]

    def test_stale_before_data(self):
        self.assertEqual(self.q("GET VAR ups ups.status"), "ERR DATA-STALE\n")

    def test_session(self):
        feed(self.hub, el30_registers(soc=77, volts=0))
        self.assertEqual(self.q("USERNAME monuser"), "OK\n")
        self.assertEqual(self.q("PASSWORD secret"), "OK\n")
        self.assertEqual(self.q("LOGIN ups"), "OK\n")
        self.assertEqual(self.q("PRIMARY ups"), "OK PRIMARY-GRANTED\n")
        self.assertEqual(self.q("GET VAR ups ups.status"), 'VAR ups ups.status "OB DISCHRG"\n')
        self.assertEqual(self.q("GET VAR ups battery.charge"), 'VAR ups battery.charge "77"\n')
        self.assertEqual(self.q("GET NUMLOGINS ups"), "NUMLOGINS ups 1\n")
        listing = self.q("LIST VAR ups")
        self.assertTrue(listing.startswith("BEGIN LIST VAR ups\n"))
        self.assertIn('VAR ups device.mfr "BLUETTI"\n', listing)
        self.assertTrue(listing.endswith("END LIST VAR ups\n"))
        self.assertEqual(self.q('LIST UPS'), 'BEGIN LIST UPS\nUPS ups "BLUETTI EL30V2"\nEND LIST UPS\n')
        # a port with a single device answers any ups name (UGREEN uses a fixed one)
        self.assertEqual(self.q("GET VAR qnapups battery.charge"), 'VAR qnapups battery.charge "77"\n')
        self.assertEqual(self.q("FSD ups"), "OK FSD-SET\n")
        self.assertTrue(self.q("GET VAR ups ups.status").startswith('VAR ups ups.status "FSD OB'))
        self.assertEqual(self.srv.handle("LOGOUT", self.sess), ("OK Goodbye\n", True))

    def test_unknown_name_with_two_devices(self):
        hub = Hub(config.from_dict({"devices": [
            {"name": "a", "ip": "10.0.0.5", "model": "EL30V2", "nut": {"port": 13493, "ups_name": "a"}},
            {"name": "b", "ip": "10.0.0.6", "model": "EL30V2", "nut": {"port": 13493, "ups_name": "b"}}]}))
        srv = NutServer(hub, "127.0.0.1", 0, hub.entries)
        self.assertEqual(srv.handle("GET VAR ups ups.status", self.sess)[0], "ERR UNKNOWN-UPS\n")

    def test_auth(self):
        self.hub.cfg.nut_require_auth = True
        self.q("USERNAME monuser")
        self.q("PASSWORD wrong")
        self.assertEqual(self.q("LOGIN ups"), "ERR ACCESS-DENIED\n")


class ApcTests(unittest.TestCase):
    def test_status(self):
        hub = make_hub()
        e = feed(hub, el30_registers(soc=64, volts=0, ac_out=100))
        text = "".join(status_lines(hub.snapshot(e), "el30", "host"))
        self.assertIn("STATUS   : ONBATT\n", text)
        self.assertIn("BCHARGE  : 64.0 Percent\n", text)
        self.assertIn("STATFLAG : 0x05000010\n", text)
        self.assertIn("NOMPOWER : 600 Watts\n", text)
        self.assertTrue(text.startswith("APC      : 001,"))

    def test_commlost_and_framing(self):
        hub = make_hub()
        srv = ApcNisServer(hub, "127.0.0.1", 0, hub.entries[0])
        data = srv.respond("status")
        self.assertTrue(data.endswith(b"\x00\x00"))
        lines, pos = [], 0
        while True:
            (n,) = struct.unpack_from("!H", data, pos)
            pos += 2
            if n == 0:
                break
            lines.append(data[pos:pos + n].decode())
            pos += n
        self.assertIn("STATUS   : COMMLOST\n", lines)
        self.assertTrue(any(x.startswith("STATFLAG : 0x05000100") for x in lines))


class FpCaptureTests(unittest.TestCase):
    """Payloads exactly as captured from the Bluetti FP (serial 2621131505728) on 2026-12-17.

    FP framing differs from Elite V2: modbus address byte is 0x00 instead of 0x01, AC input power
    (reg 146) is an inverted int16, battery voltage (reg 100) is 0.1 V per count, and read responses
    do not echo the start register.
    """

    FP_TOPIC = "PUB/FP/2621131505728"
    # write-multiple block 100..211: soc 85, model "FP", ac_out 270 W, ac_in -270 W, batt 20.0 V
    FP_W100 = ("01f8016e00020cb20000001000640070e000c800010055000027a227a200000001000100005046000000000000000000"
               "00c040479c02620000000100010001068a00020000000000000000000000000000000000000000000000000000000000"
               "0000000000010e000000000000fef2ffff000a000000000000212d00000000000021be00000000000000000002000000"
               "000000000000000000000000781770002000000000000000000000000000000000000000000000000000000000000000"
               "000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000"
               "006d5e")
    # spontaneous event, grid_sw=0 even though the unit sits on mains (FP semantics unknown)
    FP_EVENT = ("01f80200000000b2000001492261635f73773d312c64635f73773d302c70765f73773d302c"
                "677269645f73773d302c736f633d3835229226")
    # app read response (16 registers): start register not echoed, [10]=0x00
    FP_READ = "01f80f00000000c5000000032000000000000100000000000500000000000000000000000000000000000407e196d4"

    @staticmethod
    def fp_report(start, values, addr=0x00):
        """encode_report with the FP modbus address byte."""
        body = bytes([addr, 0x10]) + struct.pack("!HHB", start, len(values), len(values) * 2)
        body += struct.pack(f"!{len(values)}H", *values)
        return (b"\x01\xf8\x01\x6e\x00\x02\x0c\xb2\x00\x00" + body + struct.pack("<H", crc16_modbus(body)))

    def make_hub(self, **over):
        dev = {"name": "fp", "serial": "2621131505728", "model": "FP", "nut": {"port": 13494}}
        dev.update(over)
        return Hub(config.from_dict({"devices": [dev]}))

    def feed(self, hub, payloads, entry=None):
        for p in payloads:
            entry = hub.on_publish(entry, "192.168.20.186", self.FP_TOPIC, p)
        return entry

    def test_real_report_decodes(self):
        b = decode_report(bytes.fromhex(self.FP_W100))
        self.assertEqual((b.start, len(b.values)), (100, 112))
        self.assertEqual(b.values[2], 85)                      # soc
        self.assertEqual(decode_ascii_swapped(b.values[10:16]), "FP")

    def test_snapshot_matches_ble_ground_truth(self):
        hub = self.make_hub()
        e = self.feed(hub, [bytes.fromhex(self.FP_W100), self.fp_report(1314, [1215]), self.fp_report(2011, [1, 0])])
        self.assertEqual((e.state.reports, e.state.decode_errors), (3, 0))
        s = hub.snapshot(e)
        self.assertFalse(s.stale)
        self.assertEqual(s.charge, 85)
        self.assertEqual(s.ac_out_w, 270)
        self.assertEqual(s.grid_in_w, 270)                     # 0xfef2 -> -270 -> +270 W in
        self.assertAlmostEqual(s.input_voltage, 121.5)
        self.assertAlmostEqual(s.battery_voltage, 20.0)        # reg 100 = 200, /10 on FP
        self.assertAlmostEqual(s.load_pct, 15.0)               # 270 W / 1800 W
        self.assertTrue(s.online)
        self.assertEqual(s.nut_status, "OL")

    def test_read_response_counted_but_not_applied(self):
        hub = self.make_hub()
        e = self.feed(hub, [bytes.fromhex(self.FP_READ)])
        self.assertEqual((e.state.polls, e.state.reports, e.state.decode_errors), (1, 0, 0))
        self.assertIsNone(hub.snapshot(e).charge)              # start register unknown -> nothing applied

    def test_grid_sw_event_does_not_force_ob(self):
        hub = self.make_hub(use_events=False)
        e = self.feed(hub, [bytes.fromhex(self.FP_W100), self.fp_report(1314, [1215])])
        self.feed(hub, [bytes.fromhex(self.FP_EVENT)], entry=e)
        s = hub.snapshot(e)
        self.assertTrue(s.online)                              # voltage stays authoritative on FP
        self.assertEqual(s.nut_status, "OL")
        # ...and a real voltage drop still transfers to battery
        self.feed(hub, [self.fp_report(1314, [0])], entry=e)
        self.assertTrue(hub.snapshot(e).on_battery)

    def test_fp_bms_address_byte(self):
        # the FP also sends battery-stat blocks with modbus address 0x29 (BMS sub-unit, capture-verified)
        b = decode_report(self.fp_report(6300, list(range(6, 16)), addr=0x29))
        self.assertEqual(b.start, 6300)

    def test_elite_framing_still_works(self):
        # address byte 0x01 must keep decoding (regression guard for the framing relaxation)
        p = bytearray(encode_report(1314, [2301]))
        body = bytes(p[10:-2])
        p[-2:] = struct.pack("<H", crc16_modbus(body))
        self.assertEqual(decode_report(bytes(p)).values, [2301])


class ConfigTests(unittest.TestCase):
    def test_shared_nut_port(self):
        cfg = config.from_dict({"devices": [
            {"name": "a", "ip": "1.1.1.1", "nut": {"port": 3493, "ups_name": "a"}},
            {"name": "b", "ip": "1.1.1.2", "nut": {"port": 3493, "ups_name": "b"}}]})
        self.assertEqual(len(cfg.devices), 2)

    def test_duplicate_port(self):
        with self.assertRaises(ValueError):
            config.from_dict({"devices": [
                {"name": "a", "ip": "1.1.1.1", "nut": 3493},
                {"name": "b", "ip": "1.1.1.2", "nut": 3493}]})

    def test_unknown_key(self):
        with self.assertRaises(ValueError):
            config.from_dict({"devices": [{"name": "a", "ip": "1", "bogus": 1}]})


if __name__ == "__main__":
    unittest.main()
