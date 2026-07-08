# Deployment auf dem Pi („Technikraum", hems.fritz.box)

Dieses Repo ist die Source of Truth für den EnOcean↔MQTT-Dienst mit
Home-Assistant-Discovery, wie er auf dem Pi im Container
`ha_enoceanmqtt_dev` läuft.

## Bestandteile

- **Basis:** [embyt/enocean-mqtt](https://github.com/embyt/enocean-mqtt) master (v0.1.4, `97acf89`)
- **HA-Overlay:** [mak-gitdev/HA_enoceanmqtt](https://github.com/mak-gitdev/HA_enoceanmqtt) develop (`06e4557`)
- **Custom:** Cover-Positions-Tracking für Eltako FSB14, A5-Positions-Feedback,
  UTE-Teach-In-Fix u. a. (siehe Commit „Import production state …")
- **EnOcean-Lib:** [mak-gitdev/enocean](https://github.com/mak-gitdev/enocean) @ `7956cce` (im Dockerfile gepinnt)

## Laufzeitumgebung auf dem Pi

- Docker-Kontext: `rpi` (`ssh://coretex@hems.fritz.box`)
- Container: `ha_enoceanmqtt_dev`, Restart-Policy `unless-stopped`
- Gerät: `/dev/ttyAMA0` (EnOcean-Pi-Hat) → im Container `/dev/enocean`
- Volume: `coretex_ha_enoceanmqtt_config` → `/config`
  (enthält `enoceanmqtt.conf`, `cover_positions.json`)
- MQTT-Broker: `10.0.16.3:1883`, Discovery-Prefix `homeassistant/`

## Image bauen und Container erneuern

Auf dem Mac (Docker-Kontext `rpi` baut direkt auf dem Pi):

```sh
docker --context rpi build -t ha_enoceanmqtt:latest .

docker --context rpi rm -f ha_enoceanmqtt_dev
docker --context rpi run -d \
  --name ha_enoceanmqtt_dev \
  --restart unless-stopped \
  --device /dev/ttyAMA0:/dev/enocean \
  -v coretex_ha_enoceanmqtt_config:/config \
  ha_enoceanmqtt:latest
```

## Backups in diesem Repo

`deploy/config-backup/` enthält Sicherungen des `/config`-Volumes und der
Laufzeit-Gerätedatenbank:

- `enoceanmqtt.conf` – Geräteliste (Eltako-Aktoren, virtuelle Sender ab
  Base-ID `0xFFF5E700`); enthält keine Passwörter
- `cover_positions.json` – letzte bekannte Rollladen-Positionen (Laufzeitstand)
- `device_db.json` – TinyDB der per MQTT-Discovery angelegten Geräte
  (Laufzeitstand; wird vom Dienst neu erzeugt, Backup nur zur Sicherheit)

Nach Config-Änderungen im laufenden Betrieb das Backup aktualisieren:

```sh
docker --context rpi cp ha_enoceanmqtt_dev:/config/enoceanmqtt.conf deploy/config-backup/
```

## Hinweise

- Die Zusatzabhängigkeiten des Overlays (`pyyaml`, `tinydb`) und die
  gepinnte enocean-Lib stehen nur im Dockerfile, nicht in `setup.py` —
  bei Nicht-Docker-Installationen manuell installieren.
- Historie: Bis Juli 2026 lebte dieser Stand ausschließlich im
  beschreibbaren Layer des Containers; das Image vom 30.04.2026 ist
  älter als der Code. Nach dem nächsten Image-Build aus diesem Repo
  ist das behoben.
