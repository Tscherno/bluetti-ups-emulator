import json
import os
import tempfile
import unittest

from bluetti_ups import config


class HaAddonOptions(unittest.TestCase):
    OPTS = {
        "mode": "proxy", "http_port": 8099, "log_level": "INFO", "low_battery_percent": 25,
        "low_runtime_minutes": 5, "stale_mode": "hold", "settings_check": True, "snmp_community": "home",
        "capture": False,
        "devices": [
            {"name": "garden", "ip": "192.168.1.50", "model": "EL30V2", "nut_port": 3493, "apcupsd_port": 3561,
             "snmp_port": 161},
            {"name": "basement", "serial": "2433000000000", "nut_port": 3494, "nut_ups_name": "bluetti"},
        ],
    }

    def test_translation(self):
        cfg = config.from_dict(config.ha_options_to_raw(self.OPTS))
        self.assertEqual(cfg.broker.mode, "proxy")
        self.assertEqual(cfg.http_port, 8099)
        self.assertEqual(cfg.defaults.low_battery_percent, 25)
        self.assertEqual(cfg.state_file, "/data/state.json")
        self.assertIsNone(cfg.capture_file)
        g, b = cfg.devices
        self.assertEqual((g.ip, g.model, g.nut.port, g.apcupsd.port, g.snmp.port, g.snmp.community),
                         ("192.168.1.50", "EL30V2", 3493, 3561, 161, "home"))
        self.assertEqual((b.serial, b.nut.port, b.nut.ups_name, b.apcupsd.port, b.snmp.port),
                         ("2433000000000", 3494, "bluetti", None, None))

    def test_yaml_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            opts, yml = os.path.join(tmp, "options.json"), os.path.join(tmp, "config.yaml")
            with open(opts, "w") as fh:
                json.dump(self.OPTS, fh)
            cfg, src = config.load_ha_addon(opts, yml)
            self.assertEqual((src, len(cfg.devices)), (opts, 2))
            with open(yml, "w") as fh:
                fh.write("devices:\n  - {name: x, ip: 10.0.0.1, nut: 3493}\n")
            cfg, src = config.load_ha_addon(opts, yml)
            self.assertEqual((src, [d.name for d in cfg.devices], cfg.state_file), (yml, ["x"], "/data/state.json"))


if __name__ == "__main__":
    unittest.main()
