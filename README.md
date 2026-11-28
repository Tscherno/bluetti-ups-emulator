# bluetti-ups-emulator

🇩🇪 [Deutsche Version](README.de.md)

[![tests](https://github.com/Tscherno/bluetti-ups-emulator/actions/workflows/tests.yml/badge.svg)](https://github.com/Tscherno/bluetti-ups-emulator/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Use **BLUETTI power stations** (Elite 30 V2, Elite 100 V2, …) as a **network UPS** for your NAS – fully local,
no Bluetooth, no cloud login. The emulator speaks the protocols NAS systems already understand:

| Protocol | Default port | Typical clients |
|---|---|---|
| **NUT** (`upsd`) | TCP 3493 | Synology "UPS server", UGREEN UGOS, TrueNAS, Proxmox, Home Assistant, `upsmon` |
| **apcupsd NIS** | TCP 3551 | Unraid (cable *Ether*, type *Net*), QNAP, apcupsd clients |
| **SNMP v1/v2c** (UPS-MIB, RFC 1628) | UDP 161 | UGREEN "SNMP", NUT `snmp-ups` (`mibs=ietf`), monitoring tools |

Each power station gets its own ports, so one container can serve several UPS units to several NAS systems.

![Status page](docs/images/status-page-en.png)

*Built-in status page (demo data): one unit on mains, one on battery with a settings warning.*

## How it works

BLUETTI Wi-Fi models keep a permanent, **unencrypted MQTT connection** to `iotde.bluettipower.com:18760` and push
their measurements as Modbus register blocks. The devices themselves expose no open port, so they cannot be polled.

The container pretends to be that server (via a local DNS override):

```
BLUETTI ──MQTT :18760──► bluetti-ups ──unchanged──► BLUETTI cloud   (the app keeps working)
                             │
                             ├── NUT      :3493, :3494 …   ◄── Synology / UGREEN / TrueNAS
                             ├── apcupsd  :3551, :3552 …   ◄── Unraid
                             ├── SNMP     udp 161, 1161 …  ◄── SNMP clients
                             └── status page :8080
```

- **proxy mode** (default): every byte is relayed 1:1 to the real cloud, the container reads along.
- **Cloud or internet down:** the device session is kept alive – the container seamlessly takes over the broker role
  and data keeps flowing. Once the cloud is reachable again (and the device is not on battery) the session is
  dropped briefly so the device reconnects through the proxy.
- **local mode:** no cloud connection at all.

Highlights:

- **Instant outage detection:** the device sends a `grid_sw=0` event within ~1 s of a grid loss (the regular
  register report only comes every 30 s).
- **No false shutdowns:** if the device stops reporting (Wi-Fi hiccup), the last known state is held and, while on
  battery, charge/runtime are extrapolated from the last load (`stale_mode: hold`). The state survives container
  restarts (`state_file`).
- **Settings check:** warns (log, status page, NUT `ups.alarm`) if the AC output is off or AC-ECO is enabled –
  AC-ECO would switch the AC output off on battery under low load.
- Works with any NUT UPS name on single-device ports (UGREEN uses the fixed name `ups0`).

## Setup

### 1. Run it – Home Assistant add-on or Docker

**Home Assistant OS / Supervised:**

[![Add repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2FTscherno%2Fbluetti-ups-emulator)

or *Settings → Add-ons → Add-on Store → ⋮ → Repositories* → `https://github.com/Tscherno/bluetti-ups-emulator`.
Install *BLUETTI UPS Emulator*, add your devices in the configuration tab and start it. The status page appears
in the sidebar. Details: [addon/DOCS.md](addon/DOCS.md). Use the IP of the Home Assistant host as "Docker host"
in the following steps.

**Docker:**

```bash
git clone https://github.com/Tscherno/bluetti-ups-emulator.git
cd bluetti-ups-emulator
cp config.example.yaml config.yaml   # adjust devices and ports
docker compose up -d --build
```

The Docker host needs a **static IP** and – like your router, switch and access point – should itself be powered
by a UPS. Host networking (as in `docker-compose.yml`) keeps the real source IPs of the devices.

> Port conflicts: on Unraid, port 8080 is often taken and Unraid's own apcupsd binds 3551 as NIS server once
> enabled. Use e.g. `http.listen: 0.0.0.0:8099` and apcupsd ports 3561/3562.

### 2. DNS override

Point these two names to the Docker host (local DNS record in UniFi, Pi-hole, AdGuard, Fritz!Box …):

| Hostname | Target |
|---|---|
| `iotde.bluettipower.com` | Docker host IP |
| `iot.bluettipower.com` | Docker host IP |

**Do not redirect `gw.bluettipower.com`** – the device uses it for HTTPS (firmware, configuration).

Then make the device reconnect (toggle its Wi-Fi or kick it from the access point). The status page
`http://<docker-host>:8080/` shows whether it connected and reports.

> Some devices occasionally query `114.114.114.114` directly. If one keeps going straight to the cloud,
> redirect (DNAT) or block outgoing DNS from the BLUETTI IPs.

### 3. Configure your NAS

| NAS | Setting |
|---|---|
| **Unraid** | Settings → UPS Settings: *UPS cable* = Ether, *UPS type* = Net, *Device* = `<docker-host>:3551` |
| **Synology** | Control Panel → Hardware & Power → UPS → *Synology UPS server*, Docker host IP. Port 3493 and name `ups` are fixed |
| **UGREEN (NUT)** | Control Panel → UPS → *Network UPS slave*, just the IP. Port 3493, name `ups0` and user `nut` are fixed – no extra settings needed |
| **UGREEN (SNMP)** | UPS type *SNMP*, Docker host IP, community `public` (device with `snmp.port: 161`) |
| **NUT / upsmon** | `MONITOR ups@<docker-host>:3494 1 monuser secret secondary` |

Synology and UGREEN can only use port 3493, so put the device that powers them on `nut.port: 3493`.

## Configuration

See [config.example.yaml](config.example.yaml) – every option is commented. Minimal example:

```yaml
devices:
  - name: basement
    ip: 192.168.1.50          # or serial: "...", shown on the status page
    model: EL100V2
    nut: {port: 3493}
    apcupsd: {port: 3551}
    snmp: {port: 161}
```

| UPS value | Source |
|---|---|
| Online / on battery (`OL`/`OB`, `ONLINE`/`ONBATT`) | grid voltage (register 1314) ≥ `online_min_voltage`, instant `grid_sw` events |
| Charge | register 102 (SOC) |
| Runtime | capacity × SOC × 0.9 ÷ load |
| Load | AC output (142) + DC output (140) ÷ rated power |
| Low battery (`LB`/`LOWBATT`) | on battery only: SOC ≤ `low_battery_percent` **or** runtime ≤ `low_runtime_minutes` |

Defaults per model: EL30V2 288 Wh / 600 W, EL100V2 1024 Wh / 1800 W, EL200V2 2073.6 Wh / 2600 W
(override with `capacity_wh` / `nominal_w`).

## Supported devices

| Model | Status |
|---|---|
| Elite 30 V2 (EL30V2) | verified (live capture) |
| Elite 100 V2 (EL100V2) | verified (live capture) |
| Elite 200 V2 and other Wi-Fi models | probably works – please report! Enable `capture_file` and open an issue |

## Things to know

- **Keep the container running.** If the NUT/apcupsd server disappears while the NAS is on battery, apcupsd and
  NUT `upsmon` shut down by design. UGOS (UGREEN) shut down immediately in a test when the NUT server went away,
  even on mains power. Don't update the container during a power outage.
- The Home Assistant NUT integration polls every 60 s, so automations there react with up to 1 min delay.
- Debugging: `GET /api/status` returns all raw registers; `capture_file` writes every MQTT payload as JSONL.

## Development

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -t .
python -m bluetti_ups -c config.yaml -v
```

Protocol notes and sources: [docs/RESEARCH.md](docs/RESEARCH.md) (German).

## Credits

- [citroale90/ha-bluetti-local](https://github.com/citroale90/ha-bluetti-local) – discovered the local MQTT path and
  the EL30V2 register layout.
- [bluetti-official/bluetti-home-assistant](https://github.com/bluetti-official/bluetti-home-assistant),
  [warhammerkid/bluetti_mqtt](https://github.com/warhammerkid/bluetti_mqtt),
  [mariolukas/Bluetti_ESP32_Bridge](https://github.com/mariolukas/Bluetti_ESP32_Bridge) – background on the
  BLUETTI protocols.

## Disclaimer

This is not an official BLUETTI project and is not affiliated with BLUETTI / PowerOak. Use at your own risk.
The DNS override intercepts the device's connection to the vendor cloud. Test your NAS shutdown before relying on it.

## License

[MIT](LICENSE)
