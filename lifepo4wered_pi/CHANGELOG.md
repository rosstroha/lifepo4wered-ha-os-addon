# Changelog

## 0.2.8

- Clarify how to keep the UPS boot timeout, shutdown timeout, auto boot mode, and wake time unchanged. No settings or power behavior changed.

## 0.2.7

- Read unset UPS settings on first start. Keep the saved readings across updates and reinstalls that retain app configuration.
- Use **Reload settings from UPS** to replace the four displayed settings without writing to the board.
- Prefill the variable filter with `all` and show defaults below each field.

## 0.2.6

- Install and update from prebuilt ARM64 and AMD64 images. The Pi no longer downloads Alpine build packages or compiles the app.
- Refresh the Alpine packages that prevented 0.2.5 from building.

## 0.2.5

- Parse scalar and labeled `PI_RUNNING` values strictly, including signed decimal and hexadecimal output.
- Replace Core service-call observation with authoritative, deadline-bounded systemd and Supervisor teardown confirmation.
- Add crash-safe transition markers and in-process daemon/controller recovery with bounded watchdogs and retry backoff.
- Recover from every failed post-`SIGTERM` verification path without issuing an unverified host request.
- Remove Safe Host Reboot because `PI_RUNNING` can change asynchronously between a userspace read and host request; only Safe Host Shutdown is published and accepted.
- Enforce absolute controller-phase deadlines after an expected daemon exit so a live but hung controller cannot leave `PI_RUNNING=0` indefinitely.
- Force-stop the daemon for action-unclassified host teardown, preserving `PI_RUNNING` through ordinary HA OS reboots.
- Restart failed MQTT lifecycle and telemetry workers with capped backoff while a verified power-management daemon continues running.
- Publish lifecycle-specific retained button availability through an acknowledged offline, discovery, subscribe, and online sequence.
- Preserve lifecycle recovery exit attribution and child failures through orderly MQTT cleanup.
- Pin the Home Assistant base-image manifest and LiFePO4wered/Pi source revision; lock the full architecture-specific APK artifact closure with SHA-256 hashes, install only verified local artifacts, and compare each CI-built image's complete package manifest with a checked-in expectation.
- Limit declared architectures to the pinned base image's `aarch64` and `amd64` manifests, and build each declared platform in CI.

## 0.2.4

- Route UPS-initiated daemon shutdown requests to the authenticated Supervisor `POST /host/shutdown` API instead of the add-on container's `/sbin/init`.
- Fail safely with a critical error if the Supervisor token is unavailable or the host-shutdown request is rejected, times out, or cannot be reached.
- Add a Supervisor-authenticated lifecycle controller for explicit HA OS shutdown and reboot actions.
- Publish MQTT-discovered Safe Host Shutdown and Safe Host Reboot buttons that verify `PI_RUNNING=0` before requesting the host action.
- Recover from rejected Supervisor host actions by exiting the controller and restarting the app, allowing the daemon and safe-action path to recover.
- Gracefully stop the daemon for direct Supervisor host shutdowns and reboots detected through Supervisor/systemd host state.
- Restart the app if its lifecycle controller exits, and restore safe-button MQTT subscriptions after broker reconnects.
- Preserve the existing forced daemon stop for add-on restart, update, failure, and other unclassified container stops.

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
