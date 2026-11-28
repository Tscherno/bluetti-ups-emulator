# BLUETTI UPS Emulator

Makes BLUETTI power stations (Elite 30 V2, Elite 100 V2, …) available as **network UPS** for NAS systems:
NUT (Synology, UGREEN, TrueNAS, Home Assistant), apcupsd NIS (Unraid, QNAP) and SNMP (UPS-MIB).

Full documentation: <https://github.com/Tscherno/bluetti-ups-emulator>

## 1. Configure the devices

Add one entry per power station under **Devices** (YAML mode of the configuration tab):

```yaml
devices:
  - name: garden
    ip: 192.168.1.50        # or serial: "..." (shown on the status page)
    model: EL30V2
    nut_port: 3493          # Synology / UGREEN can only use 3493
    apcupsd_port: 3551
    snmp_port: 161
  - name: basement
    ip: 192.168.1.51
    model: EL100V2
    nut_port: 3494
    apcupsd_port: 3552
```

Leave a port out to not expose that protocol. The add-on uses the host network, so the ports must be free on the
Home Assistant host (the official *Network UPS Tools* add-on also uses 3493).

For every option of the full YAML format (per-device thresholds, cloud upstream, NUT users …) put a
`config.yaml` into the add-on config folder (`/addon_configs/<slug>_bluetti_ups/config.yaml`, e.g. via Samba or
the File editor). If that file exists, the options in the UI are ignored.

## 2. DNS override

Point `iotde.bluettipower.com` and `iot.bluettipower.com` to the **IP of your Home Assistant host** in your
router / DNS server. Do **not** redirect `gw.bluettipower.com`. Then reconnect the devices to Wi-Fi.
The status page in the sidebar shows when they are connected.

## 3. Point your NAS to Home Assistant

| NAS | Setting |
|---|---|
| Unraid | UPS cable *Ether*, type *Net*, device `<ha-ip>:3551` |
| Synology | *Synology UPS server*, `<ha-ip>` (port 3493) |
| UGREEN | *Network UPS slave*, `<ha-ip>` (port 3493) or SNMP, community `public` |
| Home Assistant | NUT integration, host `127.0.0.1`, port 3493 / 3494 |

## Things to know

- **Restarts:** while the add-on or the host restarts (Home Assistant OS updates reboot the host), the NAS can not
  reach its UPS server. apcupsd and NUT shut down if this happens while they run on battery; UGREEN UGOS may even
  shut down on mains power. Don't update Home Assistant during a power outage.
- The Home Assistant host, router, switch and access point must be powered by a UPS as well.
- The add-on resolves the real cloud address via 1.1.1.1 / 8.8.8.8. If you block outgoing DNS for the whole
  network, the add-on falls back to local mode (data keeps flowing, the BLUETTI app goes offline).
- The status page is fixed to port 8099 (Ingress).
