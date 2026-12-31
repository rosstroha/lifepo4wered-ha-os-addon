# LiFePO4wered HA OS Add-on Repository

Home Assistant app repository for using
[`xorbit/LiFePO4wered-Pi`](https://github.com/xorbit/LiFePO4wered-Pi) on Home Assistant OS.

## Included App

- `lifepo4wered_pi` (`LiFePO4wered-Pi Bridge`)
  - Builds and runs `lifepo4wered-cli` and `lifepo4wered-daemon` inside the app container.
  - Polls LiFePO4wered/Pi values over I2C (`/dev/i2c-1`).
  - Publishes MQTT discovery + state topics for Home Assistant sensors.
  - Publishes UPS helper entities: `ups_status`, `ups_external_power_present`, `ups_pi_running`, `ups_battery_low`.
  - Publishes a Safe Host Shutdown button that verifies daemon cleanup before requesting the HA OS host shutdown action.

## Add This Repository to Home Assistant

1. Open **Settings -> Add-ons -> Add-on Store**.
2. Click the top-right menu, then **Repositories**.
3. Add:
   - `https://github.com/rosstroha/lifepo4wered-ha-os-addon`
4. Install **LiFePO4wered-Pi Bridge**.

## Requirements

- Home Assistant OS on Raspberry Pi.
- An `aarch64` or `amd64` Home Assistant OS host. The add-on's pinned base image does not provide Arm v7/Arm v6 variants.
- LiFePO4wered/Pi hardware connected.
- I2C enabled on the HA OS host so `/dev/i2c-1` exists. Use Home Assistant OS common tasks for enabling I2C: https://www.home-assistant.io/common-tasks/os/
- MQTT broker (either the HA MQTT app or an external broker).

## I2C Requirement (Important)

If I2C is not enabled on the host, this add-on cannot communicate with the board and logs will show polling/communication errors.
After enabling I2C and rebooting, `/dev/i2c-1` should be present inside the add-on container.

## Notes

- This app uses the CLI polling path (`lifepo4wered-cli get`) for telemetry publishing.
- This app runs `lifepo4wered-daemon` in foreground mode to keep LiFePO4wered Pi-running state updated.
- The app can optionally apply `PI_BOOT_TO`, `PI_SHDN_TO`, `AUTO_BOOT`, and `WAKE_TIME` from add-on options at startup, and optionally persist changes with `CFG_WRITE`.
- Configured UPS values are verified by readback on startup; unset UPS options are treated as unmanaged and current board values are kept.
- Use Safe Host Shutdown for a manual shutdown that requires an explicit, verified UPS state; it gracefully stops the daemon and verifies `PI_RUNNING=0`. Safe Host Reboot is intentionally unavailable because `PI_RUNNING` can change asynchronously between a read and a reboot request.

## Update Safety Warning

> [!WARNING]
> During HA OS updates, the Pi must remain powered long enough to complete writes to disk.
> Increase `PI_SHDN_TO` (configure with add-on option `pi_shutdown_timeout_seconds`) so power is not cut early, which can corrupt the filesystem.
>
> Alternative workflow if you do not increase `PI_SHDN_TO`:
> 1. Shut down the Pi.
> 2. Power the Pi from USB-C instead of UPS output.
> 3. Perform the HA OS update.
> 4. Shut down the Pi again.
> 5. Power it back up from the UPS.

## Update Visibility In Home Assistant

To have updates show in the add-on settings page:

1. Bump `lifepo4wered_pi/config.yaml` `version`.
2. Keep `CHANGELOG.md` in sync with that version.
3. Push to `main`.
4. Refresh add-on repositories in Home Assistant.
5. Home Assistant will offer the new version and build it locally on update.

Home Assistant compares installed version vs repository version and then shows update availability.

## App Documentation

See [lifepo4wered_pi/DOCS.md](lifepo4wered_pi/DOCS.md) for full options and setup details.
