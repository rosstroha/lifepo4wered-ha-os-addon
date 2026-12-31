# LiFePO4wered-Pi Bridge

This app runs `lifepo4wered-cli` and `lifepo4wered-daemon` inside Home Assistant OS, polls LiFePO4wered/Pi telemetry over I2C, and publishes MQTT discovery/state topics for Home Assistant sensors.

## Requirements

- Home Assistant OS running on Raspberry Pi with the LiFePO4wered/Pi board attached.
- I2C enabled on the host (`/dev/i2c-1` must exist on HA OS).
- An MQTT broker reachable by Home Assistant.
- Supervisor API access. The app requests the default Supervisor role with `hassio_api: true`, which provides the injected `SUPERVISOR_TOKEN` used for UPS-initiated host shutdown.

## Host I2C Setup (Required)

Before starting this app, enable I2C on HA OS using the Home Assistant OS common tasks documentation, then reboot:
https://www.home-assistant.io/common-tasks/os/
If `/dev/i2c-1` is missing on host, the app cannot read LiFePO4wered values.

## Installation

Use the Home Assistant OS **app store**. If the Marketplace says “the Marketplace does not install apps,” use these steps instead.

1. As an administrator, [open the prefilled repository dialog](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Frosstroha%2Flifepo4wered-ha-os-addon) and select **Add**.
   To add it manually, go to **Settings > Apps > Install app > Menu > Repositories > Add**.
   Enter `https://github.com/rosstroha/lifepo4wered-ha-os-addon` and select **Add**.
2. In **Settings > Apps > Install app**, open **LiFePO4wered-Pi Bridge** and select **Install**.
3. If you use Home Assistant's MQTT app, leave `mqtt_host` empty to auto-discover service credentials.
4. If you use an external broker, set `mqtt_host`, `mqtt_port`, `mqtt_username`, `mqtt_password`, and optionally `mqtt_tls`.
5. Start the app.
6. Ensure MQTT integration is enabled in Home Assistant.

Sensors appear through MQTT discovery under the configured device name.

The app also publishes UPS-friendly derived entities:

- `ups_status`: textual status (`running_on_external_power`, `running_on_battery`, `battery_low`, etc.).
- `ups_external_power_present`: binary sensor for VIN/external power presence.
- `ups_pi_running`: binary sensor from LiFePO4wered `pi_running`.
- `ups_battery_low`: binary sensor derived from `vbat <= vbat_shdn`.

## Safe host lifecycle actions

Use the MQTT-discovered **Safe Host Shutdown** button for manual HA OS shutdown. It is the supported workflow when the UPS needs to know that the host is stopping:

1. For Safe Host Shutdown, the lifecycle controller sends the LiFePO4wered daemon `SIGTERM`; the daemon performs its normal cleanup, and the controller verifies `PI_RUNNING=0` before requesting HA OS shutdown.
2. After authoritative host teardown is confirmed, the launcher force-stops the daemon without reasserting `PI_RUNNING`; the verified `PI_RUNNING=0` state remains in effect through the shutdown.

Safe Host Reboot is intentionally not published or accepted. `PI_RUNNING` can change asynchronously between a userspace read and a host reboot POST, and the board has no atomic interlock for those operations. Use the standard HA OS reboot control instead of a misleadingly named safe reboot button.

The Safe MQTT button is the only pre-request verification path. Home Assistant `call_service` events express intent before Supervisor executes an action, so the app does not trust or observe them. An unclassified host restart or reboot cleanup force-stops the daemon and reasserts `PI_RUNNING=1`; Systemd `stopping` and Supervisor `shutdown` alone cannot distinguish those paths from shutdown. Restarting Home Assistant Core alone does not change the UPS state.

> [!WARNING]
> The app cannot pre-verify an externally forced host stop, power loss, app restart/update, app failure, or an action-unclassified host teardown. Those cases preserve the UPS state by force-stopping the daemon. Use Safe Host Shutdown when `PI_RUNNING=0` must be verified before a manual shutdown request.

When a safe transition or an unrequested daemon exit leaves `PI_RUNNING=0` without confirmed host teardown, the in-process supervisor restores the daemon and lifecycle controller. It records each transition atomically, enforces absolute deadlines for every active controller phase, watches ambiguous host outcomes for five seconds, and retries recovery until the daemon is alive with `PI_RUNNING=1`. The launcher establishes that daemon supervision before resolving MQTT service metadata or applying add-on UPS settings: missing broker metadata therefore retries only the MQTT workers. Requested UPS configuration failures, timeouts, and readback mismatches are retried with bounded delays and reported as configuration failures; the verified daemon and MQTT workers remain supervised, but the configuration is never presented as applied. MQTT lifecycle and telemetry bridge failures use capped `0, 1, 2, 4, 8, 10`-second backoff while the verified power-management daemon keeps running. External stop signals are deferred until either teardown is confirmed or that safe running state is restored.

## Load settings from the UPS

On the first start with this feature, the app reads the boot and shutdown timeouts, auto boot mode, and wake timer. It fills unset fields and preserves manual overrides. Refresh **Configuration** to see the readings.

The app saves the last successful reading in `ups-snapshot.json` in its public configuration folder. Updates skip the import. Reinstalls reuse the saved readings if you keep the app configuration during uninstall. Deleting the configuration removes the record. Normal telemetry polling continues independently.

To replace all four settings, including manual overrides:

1. Turn on **Reload settings from UPS** in **Configuration**.
2. Select **Save** and restart the app.
3. Refresh **Configuration**. The switch turns off after a successful import.

Reload skips all UPS and flash writes. If the import fails, check the app log and restart to retry.

## Options

- `poll_interval_seconds`: Poll interval in seconds.
- `mqtt_host`: Optional explicit MQTT hostname/IP.
- `mqtt_port`: Optional explicit MQTT port (`0` means auto from MQTT service, then fallback `1883`).
- `mqtt_username`: Optional explicit MQTT username.
- `mqtt_password`: Optional explicit MQTT password.
- `mqtt_tls`: Enable TLS for MQTT connection.
- `mqtt_discovery_prefix`: Discovery root topic (default `homeassistant`).
- `mqtt_topic_prefix`: Telemetry root topic (default `lifepo4wered`).
- `device_name`: Device name shown in Home Assistant.
- `device_identifier`: Stable MQTT/HA identifier.
- `include_variables`: Optional comma-separated names to publish (example: `vbat,vout,iout`). The default `all` publishes every available variable.
- `pi_boot_timeout_seconds`: Optional boot timeout for `PI_BOOT_TO` (`0..2550` seconds).
- `pi_shutdown_timeout_seconds`: Optional shutdown timeout for `PI_SHDN_TO` (`0..2550` seconds).
- `auto_boot_mode`: Optional `AUTO_BOOT` mode (`off`, `vbat`, `vbat_smart`, `vin`, `vin_smart`, `no_vin`, `no_vin_smart`).
- `wake_time_minutes`: Optional wake timer for `WAKE_TIME` (`0..65535` minutes).
- `reload_ups_settings`: Replace all four settings from the UPS at the next start. Defaults to off.
- `persist_to_flash`: Save configured UPS changes to flash with `CFG_WRITE=0x46` on startup. Defaults to off.
- `log_level`: `debug`, `info`, `warning`, or `error`.

## Notes

- The app maps `/dev/i2c-1` into the container.
- The app starts `lifepo4wered-daemon` to keep Pi-running state synchronized with the LiFePO4wered board.
- When the UPS asks the daemon to shut down (for example after its button press or a low-battery condition), the daemon requests an orderly HA OS shutdown through authenticated `POST http://supervisor/host/shutdown`. It does not use the `force` option.
- If the Supervisor rejects the request, times out, or cannot be reached, the helper logs a critical error and exits without attempting a container-local shutdown. Set a conservatively long `PI_SHDN_TO` while validating the complete physical shutdown path.
- The lifecycle controller publishes Safe Host Shutdown automatically; no additional add-on option is needed. Its retained lifecycle availability remains `offline` during startup and recovery and becomes `online` only after discovery and command-subscription acknowledgements.
- Variables depend on LiFePO4wered firmware/register version; unavailable variables are automatically skipped.
- Imported readings are for display. When you change a value, the app applies and verifies that override on each startup.
- To stop applying an override, clear the field, set a timer to `-1`, or select `unchanged` for auto boot. `0` and `off` are explicit values.

## Troubleshooting

- Error: `Could not open file /dev/i2c-1`:
  - I2C is not enabled on HA OS host, or host has not been rebooted after enabling it.
- Error: `I2C_REG_VER = -2`:
  - I2C bus is present but communication with the board failed (wiring, seating, power, or I2C conflict).

## Updating

Open **Settings > System > Updates** and select **Check for updates**.
Choose **LiFePO4wered-Pi Bridge**, enable **Keep backup of the last version**, and select **Update**.
Supervisor downloads the prebuilt image for your architecture from `ghcr.io/rosstroha/lifepo4wered-pi`.
