# LiFePO4wered HA OS Add-on Repository

Home Assistant app repository for using
[`xorbit/LiFePO4wered-Pi`](https://github.com/xorbit/LiFePO4wered-Pi) on Home Assistant OS.

## Included App

- `lifepo4wered_pi` (`LiFePO4wered-Pi Bridge`)
  - Builds and runs `lifepo4wered-cli` inside the app container.
  - Polls LiFePO4wered/Pi values over I2C (`/dev/i2c-1`).
  - Publishes MQTT discovery + state topics for Home Assistant sensors.

## Add This Repository to Home Assistant

1. Open **Settings -> Add-ons -> Add-on Store**.
2. Click the top-right menu, then **Repositories**.
3. Add:
   - `https://github.com/rosstroha/lifepo4wered-ha-os-addon`
4. Install **LiFePO4wered-Pi Bridge**.

## Requirements

- Home Assistant OS on Raspberry Pi.
- LiFePO4wered/Pi hardware connected and I2C enabled on host.
- MQTT broker (either the HA MQTT app or an external broker).

## Notes

- This app currently uses the CLI polling path (`lifepo4wered-cli get`) for telemetry.
- It does not run `lifepo4wered-daemon` and does not perform register writes.

## App Documentation

See [lifepo4wered_pi/DOCS.md](lifepo4wered_pi/DOCS.md) for full options and setup details.
