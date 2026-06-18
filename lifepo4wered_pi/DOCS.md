# LiFePO4wered-Pi Bridge

This app compiles and runs `lifepo4wered-cli` inside Home Assistant OS, polls LiFePO4wered/Pi telemetry over I2C, and publishes MQTT discovery/state topics for Home Assistant sensors.

## Requirements

- Home Assistant OS running on Raspberry Pi with the LiFePO4wered/Pi board attached.
- I2C enabled on the host.
- An MQTT broker reachable by Home Assistant.

## Installation

1. In Home Assistant, add this repository URL in **Settings -> Add-ons -> Add-on Store -> Repositories**.
2. Install **LiFePO4wered-Pi Bridge**.
3. If you use Home Assistant's MQTT app, leave `mqtt_host` empty to auto-discover service credentials.
4. If you use an external broker, set `mqtt_host`, `mqtt_port`, `mqtt_username`, `mqtt_password`, and optionally `mqtt_tls`.
5. Start the app.
6. Ensure MQTT integration is enabled in Home Assistant.

Sensors appear through MQTT discovery under the configured device name.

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
- `include_variables`: Optional comma-separated subset of variables to publish (example: `vbat,vout,iout`).
- `log_level`: `debug`, `info`, `warning`, or `error`.

## Notes

- The app maps `/dev/i2c-1` into the container.
- Variables depend on LiFePO4wered firmware/register version; unavailable variables are automatically skipped.
