# LiFePO4wered HA OS Add-on Repository

Home Assistant app repository for using
[`xorbit/LiFePO4wered-Pi`](https://github.com/xorbit/LiFePO4wered-Pi) on Home Assistant OS.

## Included App

- `lifepo4wered_pi` (`LiFePO4wered-Pi Bridge`)
  - Builds and runs `lifepo4wered-cli` and `lifepo4wered-daemon` inside the app container.
  - Polls LiFePO4wered/Pi values over I2C (`/dev/i2c-1`).
  - Publishes MQTT discovery + state topics for Home Assistant sensors.
  - Publishes UPS helper entities: `ups_status`, `ups_external_power_present`, `ups_pi_running`, `ups_battery_low`.

## Add This Repository to Home Assistant

1. Open **Settings -> Add-ons -> Add-on Store**.
2. Click the top-right menu, then **Repositories**.
3. Add:
   - `https://github.com/rosstroha/lifepo4wered-ha-os-addon`
4. Install **LiFePO4wered-Pi Bridge**.

## Requirements

- Home Assistant OS on Raspberry Pi.
- LiFePO4wered/Pi hardware connected.
- I2C enabled on the HA OS host so `/dev/i2c-1` exists. Use Home Assistant OS common tasks for enabling I2C: https://www.home-assistant.io/common-tasks/os/
- MQTT broker (either the HA MQTT app or an external broker).

## I2C Requirement (Important)

If I2C is not enabled on the host, this add-on cannot communicate with the board and logs will show polling/communication errors.
After enabling I2C and rebooting, `/dev/i2c-1` should be present inside the add-on container.

## Notes

- This app uses the CLI polling path (`lifepo4wered-cli get`) for telemetry publishing.
- This app runs `lifepo4wered-daemon` in foreground mode to keep LiFePO4wered Pi-running state updated.
- This app does not expose register-write settings in add-on options.

## Update Visibility In Home Assistant

To have updates show in the add-on settings page:

1. Bump `lifepo4wered_pi/config.yaml` `version`.
2. Keep `CHANGELOG.md` in sync with that version.
3. Push to `main`; the GitHub Actions workflow builds and pushes `ghcr.io/rosstroha/lifepo4wered-ha-os-addon:<version>`.
4. Refresh add-on repositories in Home Assistant.
5. Ensure the GHCR package visibility is `public`.

Home Assistant compares installed version vs repository version and then shows update availability.

## App Documentation

See [lifepo4wered_pi/DOCS.md](lifepo4wered_pi/DOCS.md) for full options and setup details.
