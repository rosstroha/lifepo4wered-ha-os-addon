# Changelog

## 0.2.4

- Route UPS-initiated daemon shutdown requests to the authenticated Supervisor `POST /host/shutdown` API instead of the add-on container's `/sbin/init`.
- Fail safely with a critical error if the Supervisor token is unavailable or the host-shutdown request is rejected, times out, or cannot be reached.

## 0.2.3

- Add optional UPS configuration settings for `AUTO_BOOT` (`auto_boot_mode`) and `WAKE_TIME` (`wake_time_minutes`).
- Add `persist_to_flash` option to save applied UPS register changes using `CFG_WRITE=0x46`.
- Fix timeout handling to match LiFePO4wered CLI scaling behavior (remove add-on-side divide-by-10).
- Align `pi_boot_timeout_seconds` and `pi_shutdown_timeout_seconds` schema ranges with register capacity (`0..2550` seconds).

## 0.2.2

- Add optional add-on settings for UPS timeout behavior: `pi_boot_timeout_seconds` and `pi_shutdown_timeout_seconds`.
- Apply configured timeout values on startup using `lifepo4wered-cli set PI_BOOT_TO` and `PI_SHDN_TO`.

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
