# Changelog

## 0.2.1

- Fallback to Supervisor local-build mode (remove prebuilt image reference) for reliable installs while GHCR access is restricted.
- Preserve daemon + UPS status helper entities from `0.2.0`.

## 0.2.0

- Run `lifepo4wered-daemon` alongside the MQTT bridge so Pi-running state is maintained.
- Add out-of-the-box UPS status entities: `ups_status`, `ups_external_power_present`, `ups_pi_running`, `ups_battery_low`.
- Include `i2c-tools` in the image for troubleshooting (`i2cdetect`).
- Switch to a prebuilt image reference (`ghcr.io/rosstroha/lifepo4wered-ha-os-addon`) for faster update rollout.

## 0.1.0

- Initial release.
- Compiles `lifepo4wered-cli` from `xorbit/LiFePO4wered-Pi` during app image build.
- Publishes LiFePO4wered telemetry via MQTT discovery/state topics.
