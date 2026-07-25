# LiFePO4wered-Pi Bridge

Home Assistant OS app that runs `lifepo4wered-daemon` and publishes LiFePO4wered/Pi I2C telemetry as MQTT-discovered sensors, including UPS status helper entities.

Important: I2C must be enabled on HA OS host first so `/dev/i2c-1` exists.

When the UPS initiates a shutdown, the app uses its default Supervisor API permission (`hassio_api: true`) to request an orderly HA OS host shutdown. See `DOCS.md` for the behavior and failure handling.

## Safe host actions

Use the MQTT-discovered **Safe Host Shutdown** and **Safe Host Reboot** buttons for manual HA OS shutdowns and reboots. Each button waits for the LiFePO4wered daemon to perform its normal cleanup and verifies `PI_RUNNING=0` before it requests the host action.

The standard HA OS host controls are also handled: service-call actions are observed before the request, while direct Supervisor shutdown/reboot routes are detected during host teardown. Externally forced host stops, add-on restarts/updates, and power loss cannot be classified, so those situations deliberately preserve the UPS state by force-stopping the daemon. See `DOCS.md` for the supported workflow and limitations.

## Update Safety Warning

> [!WARNING]
> During HA OS updates, the Pi must stay powered long enough to finish disk writes.
> Increase `PI_SHDN_TO` (set `pi_shutdown_timeout_seconds`) so power is not cut too early, which can corrupt the filesystem.
>
> If you cannot increase `PI_SHDN_TO`, use this workflow instead:
> 1. Shut down the Pi.
> 2. Power the Pi from USB-C (not the UPS output).
> 3. Run the HA OS update.
> 4. Shut down the Pi again.
> 5. Power back up from the UPS.

See `DOCS.md` for setup and configuration.
