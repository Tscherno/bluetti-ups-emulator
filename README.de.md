# bluetti-ups-emulator

🇬🇧 [English version](README.md)

Macht BLUETTI-Powerstations (Elite 30 V2, Elite 100 V2, …) für NAS-Systeme als **Netzwerk-USV** sichtbar:

- **NUT** (`upsd`, Port 3493): Synology "Synology UPS server", UGREEN UGOS, TrueNAS, Proxmox, Home Assistant
- **apcupsd NIS** (Port 3551): Unraid (Kabel "Ether", Typ "Net"), QNAP, apcupsd-Clients
- **SNMP v1/v2c** (UDP 161, optional): Standard-UPS-MIB (RFC 1628), z. B. UGREEN „SNMP", NUT `snmp-ups` (`mibs=ietf`), Monitoring-Tools

Komplett lokal, ohne Bluetooth, ohne Cloud-Login. Pro Gerät gibt es eigene Ports.

![Statusseite](docs/images/status-page-en.png)

*Eingebaute Statusseite (Demodaten): eine Box am Netz, eine im Akkubetrieb mit Einstellungswarnung.*

## So funktioniert es

Die Boxen bauen von sich aus eine dauerhafte, **unverschlüsselte MQTT-Verbindung** zu
`iotde.bluettipower.com:18760` auf. Darüber schicken sie ihre Messwerte als Modbus-Registerblöcke.
Sie selbst lauschen auf keinem einzigen Port, abfragen kann man sie also nicht.

Der Container gibt sich per DNS-Umleitung als dieser Server aus:

```
Bluetti ──MQTT:18760──► bluetti-ups ──unverändert──► Bluetti-Cloud   (App funktioniert weiter)
                            │
                            ├── NUT      :3493 / :3494 …  ◄── Synology / UGREEN
                            ├── apcupsd  :3551 / :3552 …  ◄── Unraid
                            └── Status   :8080
```

- **proxy** (Standard): Alles wird 1:1 an die echte Cloud weitergereicht, nebenbei liest der Container mit.
- **Cloud oder Internet weg:** Die Sitzung bleibt stehen. Der Container übernimmt nahtlos die Rolle des Brokers, die Werte laufen weiter.
  Sobald die Cloud wieder erreichbar ist (und das Gerät nicht gerade auf Akku läuft), wird die Sitzung
  kurz getrennt. Das Gerät verbindet sich dann neu über den Proxy.
- **local:** gar keine Cloud-Verbindung.

## Einrichtung

### 1. Starten: Home-Assistant-Add-on oder Docker

**Home Assistant OS / Supervised:**

[![Repository zu Home Assistant hinzufügen](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2FTscherno%2Fbluetti-ups-emulator)

oder *Einstellungen → Add-ons → Add-on Store → ⋮ → Repositories* → `https://github.com/Tscherno/bluetti-ups-emulator`.
*BLUETTI UPS Emulator* installieren, Geräte im Reiter Konfiguration eintragen und starten. Die Statusseite
erscheint in der Seitenleiste. Details: [addon/DOCS.md](addon/DOCS.md). In den folgenden Schritten ist der
„Docker-Host" dann der Home-Assistant-Host.

**Docker:**

```bash
cp config.example.yaml config.yaml   # Geräte/Ports anpassen
docker compose up -d --build
```

Der Host sollte eine **feste IP** haben und, genau wie Router, Switch und Access-Point, selbst an einer USV hängen.

### 2. DNS-Umleitung im Router

Diese beiden Namen auf die IP des Docker-Hosts zeigen lassen:

| Hostname | Ziel |
|---|---|
| `iotde.bluettipower.com` | IP des Docker-Hosts |
| `iot.bluettipower.com` | IP des Docker-Hosts |

**`gw.bluettipower.com` NICHT umleiten.** Darüber laufen die HTTPS-Aufrufe der Box (Firmware, Konfiguration).

- **UniFi:** *Settings → Policy Engine → DNS* (bzw. *Policy Table → DNS Record*), Typ A
- **Pi-hole / AdGuard:** Local DNS Record bzw. DNS Rewrite

Danach die Box einmal neu ins WLAN bringen (WLAN-Modul aus/an oder Gerät neu starten), damit sie den Namen neu auflöst.

> Die Box fragt gelegentlich direkt `114.114.114.114` an und umgeht damit den Router-DNS. Läuft sie danach
> wieder direkt zur Cloud, im Router ausgehendes DNS (UDP/TCP 53) der Bluetti-IPs auf den eigenen
> DNS umbiegen (DNAT) oder blockieren.

Ob es klappt, zeigt die Statusseite `http://<docker-host>:8080/` (Spalte *Connected*, *Reports*).

### 3. NAS einrichten

| NAS | Einstellung |
|---|---|
| **Synology** | Systemsteuerung → Hardware & Energie → USV → *Synology USV-Server*, IP des Docker-Hosts. Port 3493 ist fest, deshalb dort das Gerät mit `nut.port: 3493` hinlegen. Weitere Geräte nur für andere Clients. |
| **UGREEN (UGOS)** | Systemsteuerung → USV → *Network UPS slave*, nur die IP. Port (3493), USV-Name (`ups0`) und Benutzer (`nut`) sind fest eingestellt. Das Gerät mit `nut.port: 3493` beantwortet jeden Namen, es passt also ohne weitere Einstellung |
| **Unraid** | Settings → UPS Settings: *UPS cable* = Ether, *UPS type* = Net, *Device* = `<docker-host>:3551` |
| **UGREEN (SNMP)** | USV-Typ *SNMP*, IP des Docker-Hosts, Community `public` (Gerät mit `snmp.port: 161`) |
| **NUT allgemein** | `MONITOR ups@<docker-host>:3494 1 monuser secret secondary` |

Synology akzeptiert nur Port 3493 und den Namen `ups`. Für mehrere Synologys an verschiedenen Bluettis braucht es
pro Gerät einen eigenen Container oder eine eigene IP.

## Werte und Logik

| USV-Wert | Quelle |
|---|---|
| Netz da / Akkubetrieb (`OL`/`OB`, `ONLINE`/`ONBATT`) | Netzspannung (Register 1314) ≥ `online_min_voltage` |
| Ladung | Register 102 (SOC) |
| Restlaufzeit | Kapazität × SOC × 0,9 ÷ Last (Wahlweise Register 104, noch unbestätigt) |
| Last | AC-Ausgang (142) + DC-Ausgang (140) ÷ Nennleistung |
| Low Battery (`LB`/`LOWBATT`) | nur auf Akku: SOC ≤ `low_battery_percent` **oder** Restzeit ≤ `low_runtime_minutes` |
| Netzausfall sofort | Ereignis `grid_sw=0` der Box (< 1 s), die Register bestätigen alle 30 s |
| keine Daten seit `stale_seconds` | `stale_mode: hold` (Standard): letzter Zustand bleibt stehen. Auf Akku wird der Ladestand anhand der letzten Last heruntergerechnet, `LB` kommt also, wenn die Schätzung die Grenze erreicht. `strict`: auf Akku sofort `LB`, sonst `DATA-STALE`/`COMMLOST` |

**Einstellungs-Check** (`settings_check: true`): Ist der AC-Ausgang der Box aus (Register 2011) oder AC-ECO an
(2017, schaltet AC im Akkubetrieb unter einer Lastschwelle ab), erscheint eine Warnung im Log, auf der Statusseite und
in NUT `ups.alarm`. In Home Assistant heißt dieser Sensor „Alarme". Die USV-Status-Flags bleiben davon unberührt.

Der letzte Zustand wird in `state_file` gespeichert und übersteht einen Neustart des Containers.

**Was der Emulator nicht verhindern kann:** Ist der Container selbst nicht erreichbar, während die NAS auf
Akku läuft, fährt apcupsd nach wenigen fehlgeschlagenen Abfragen fest einprogrammiert herunter
("loss of comm with NIS master while on batteries"). NUTs `upsmon` verhält sich genauso. Container also nicht
während eines Stromausfalls neu starten oder aktualisieren lassen.

Vorgabewerte pro Modell: EL30V2 288 Wh / 600 W, EL100V2 1024 Wh / 1800 W, EL200V2 2073,6 Wh / 2600 W.
Abweichende Werte lassen sich pro Gerät mit `capacity_wh` / `nominal_w` setzen.

**Verifiziert** ist die Registerbelegung für EL30V2 und EL100V2 (Live-Mitschnitt). Die Elite 200 V2 nutzt sehr
wahrscheinlich dieselbe Belegung, das muss aber ein Mitschnitt bestätigen. Dafür schreibt `capture_file` jede
Nachricht als Hex in eine JSONL-Datei, `/api/status` zeigt die Roh-Register.

**UGREEN-Hinweis:** UGOS hat sich im Test sofort heruntergefahren, als der NUT-Server (der Container) weg war –
unabhängig von der eingestellten Wartezeit. Den Container also nie für längere Zeit stoppen.

## Haftungsausschluss

Kein offizielles BLUETTI-Projekt, keine Verbindung zu BLUETTI/PowerOak. Nutzung auf eigenes Risiko. Die DNS-Umleitung
greift in die Verbindung der Box zur Hersteller-Cloud ein. Teste das Herunterfahren deines NAS selbst, bevor du dich darauf verlässt.

## Entwicklung

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -t .
python -m bluetti_ups -c config.yaml -v
```

Hintergrund und Quellen: [docs/RESEARCH.md](docs/RESEARCH.md)
