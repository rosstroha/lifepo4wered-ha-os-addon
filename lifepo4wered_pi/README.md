# LiFePO4wered-Pi Bridge

Home Assistant OS app that runs `lifepo4wered-daemon` and publishes LiFePO4wered/Pi I2C telemetry as MQTT-discovered sensors, including UPS status helper entities.

## Host I2C and UART Setup (Required)

Configure the host boot settings through the [Home Assistant OS common tasks](https://www.home-assistant.io/common-tasks/os/)
guidance, then reboot:

1. Enable I2C on GPIO2/GPIO3 so `/dev/i2c-1` exists.
2. Enable UART on GPIO14/TX and disable the serial login console.

After reboot, start the add-on and confirm its log does not report `Could not open file /dev/i2c-1`.
The add-on only verifies I2C; it cannot reliably validate the electrical UART shutdown signal from inside the container.
Do not use a HAT or UART peripheral that holds TX high after shutdown.

UART on GPIO14/TX lets the board detect actual host shutdown completion. Without it, `PI_SHDN_TO` is only a final
hard-power cutoff, not proof that Home Assistant OS is safe to power off.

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
