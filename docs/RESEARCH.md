# Recherche: Bluetti-Datenzugriff (Stand 2026-11-28)

## Zugriffswege der untersuchten Projekte

| Projekt | Transport | Lokal? | EL30V2 / EL100V2 |
|---|---|---|---|
| bluetti-official/bluetti-home-assistant | Cloud (OAuth2 `sso.bluettipower.com`, REST + STOMP/WSS `gw.bluettipower.com`) **oder** BLE (verschlüsselt, Key kommt aus der Cloud) | BLE ja, aber Key-Abruf einmalig über Cloud | beide unterstützt (Treiber `OakPortableDevice` gen2) |
| citroale90/ha-bluetti-local | Gerät verbindet sich **ausgehend** per unverschlüsseltem MQTT 3.1.1 auf TCP 18760. Lokaler Broker + DNS-Umleitung von `iot/gw/gwpry/iotde.bluettipower.com` | **ja, komplett lokal** | nur EL30V2 getestet (FW IoT 8024.14) |
| warhammerkid/bluetti_mqtt | BLE, Modbus-RTU über GATT (ff01/ff02), Klartext | ja | nein (alte Geräte; neue FW verschlüsselt, Fork nhurman mit AES) |
| mariolukas/Bluetti_ESP32_Bridge | wie oben, ESP32/NimBLE, Klartext | ja | nein |
| DuBistMutig/bluetti2mqtt | HA-Add-on-Wrapper um ftrueck/bluetti_mqtt (BLE) | ja | nicht dokumentiert |

## Lokales MQTT-Protokoll (aus ha-bluetti-local)

- Topic `PUB/EL30V2/<serial>`, Subscribe `SUB/EL30V2/<serial>`
- Payload: `01 F8 | cycle(2) | 6 Byte ? | 01 10 | start(2) | count(2) | bytecount(1) | regs BE ... | CRC16/MODBUS LE über payload[10:-2]`
- Register: SOC 102, Restzeit 104 (`raw*167/10000` h), Modell 110 (6 W, ASCII byte-swapped), Serial 116 (4 W),
  DC-Out 140, AC-Out 142, PV-In 144, Grid-In 146 (W), Netzspannung 1314 (/10 V), AC an 2011, DC an 2012
- Netzausfall-Erkennung: Netzspannung ≈ 0 und Grid-In = 0

## Portscan eines EL30V2 (WLAN-Modul von Espressif)

Kein einziger offener TCP-Port (alle 65535 gescannt, Standardports mit 4 s Timeout nachgeprüft). Das Gerät ist reiner Client
und lässt sich nicht abfragen, nur abhören bzw. umleiten. WLAN-Latenz schwankt stark (35–2000 ms).

## Live-Mitschnitt 2026-11-28 (EL30V2 FW IoT ?, EL100V2)

- Beide Geräte: dauerhafte MQTT-Session zu `iotde.bluettipower.com:18760` (UniFi-Flows), HTTPS zu `gw.bluettipower.com:443`.
- Beide senden **identische Blockstruktur** (Reportzyklus ~25 s): 0+21, 100+100, 1100+70/82, 1200+92/93, 1300+31,
  1400+60, 1500+34, 2000+93/94, 2200+103/104, 3700+11, 6000+54, 6100+104, 6300+8/20, 7000+14, 11000+127, 11127+26;
  EL100V2 zusätzlich 12000+127, 12127+82, 13600+127, 13727+101.
- Modellregister 110 liefert "EL30V2" bzw. "EL100V2" -> Registerbelegung für EL100V2 bestätigt.
- Werte plausibel (SOC 102, AC-Out 142, Grid-In 146, Netzspannung 1314/10).
- Register 104 ist **keine Restlaufzeit**: EL30V2 beim Laden (99 %) = 5, EL100V2 voll, 319 W Last = 3984. Vermutlich
  Restladezeit in Minuten bzw. etwas anderes -> Laufzeit wird berechnet.
- Register 100 = Akkuspannung /100 (EL30V2 ~16,5 V → 5s LiFePO4, EL100V2 ~54 V → 16s), 101 = Akkustrom /10, 103 = 1 beim Laden.
- **Ereignisse** (`01 49`, Text in Anführungszeichen + 2 Byte Prüfsumme): `"ac_sw=1,dc_sw=1,pv_sw=0,grid_sw=0"`, `"soc=99"`.
  Kommen sofort bei Änderung: Netz aus → `grid_sw=0` nach < 1 s, Register-Report erst bis zu 30 s später.
- **Cloud-Polls** (nur bei offener App, ~1/s): SUB-Topic mit `01 F8 0F <start:2> …  01 03 <start> <count> CRC`,
  Antwort auf PUB mit `01 F8 0F <start:2> … 01 03 <bytes> <regs…> CRC`.
- **Vor-Protokoll** nach Gerätestart: Frames mit erstem Byte 0x00 (`kind:2 size:2 body`), kind 1 = Modul-ID
  (Antwort `00 01 00 04` + Zeit), kind 2 = `<MODELL>&<serial>` (Antwort `00 02 00 01 01`).
- Die Cloud schließt die alte Session, wenn die Box eine neue aufbaut (MQTT-Client-Takeover). Der EL30V2 (schwaches WLAN)
  verbindet sich häufig neu.
- Die Bluetti-App (iPhone) verbindet sich ebenfalls zu `iotde:18760`, nicht-MQTT-Protokoll, wird blind durchgereicht.
- Netzausfalltest per Zwischenstecker (EL100V2, 2026-11-28 09:50): OB nach 1 s, OL nach 1 s.
- Noch offen: Langzeitverhalten im lokalen Modus (einmal hat der EL30V2 die lokale Session nach 20 s beendet).

## NAS-Clients (beobachtet)

- **UGREEN UGOS** „Network UPS slave": Port 3493, USV-Name `ups0`, Benutzer `nut`, versucht zuerst `STARTTLS`, fragt ca. alle 5 s ab.
  Fällt der NUT-Server weg, hat sich das UGREEN im Test sofort heruntergefahren bzw. war nicht mehr erreichbar (Wartezeit ignoriert).
- **UGREEN UGOS** „SNMP": UPS-MIB (RFC 1628), v1-Probe auf sysObjectID, danach v2c-GETs auf upsBattery/upsInput/upsOutput/upsConfig.
- **Unraid apcupsd** (Net-Modus): fährt nach ~5 fehlgeschlagenen Abfragen hart herunter, wenn der NIS-Master auf Akku weg ist (fest im Code).

## NAS-Seite

- **apcupsd NIS**, TCP 3551 (Unraid: UPS-Typ "Net"; auch QNAP, Home Assistant apcupsd)
- **NUT upsd**, TCP 3493 (Synology "Synology UPS server", UGREEN UGOS, TrueNAS, Unraid NUT-Plugin). Synology erwartet `upsname=ups`, User `monuser`/`secret`.
- Mehrere Geräte: ein Port bzw. eine Instanz pro Gerät (für Synology nötig, weil der UPS-Name fest ist).
