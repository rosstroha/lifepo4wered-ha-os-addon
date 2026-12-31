# LiFePO4wered-Pi Bridge

Home Assistant OS app that runs `lifepo4wered-daemon` and publishes LiFePO4wered/Pi I2C telemetry as MQTT-discovered sensors, including UPS status helper entities.

Important: I2C must be enabled on HA OS host first so `/dev/i2c-1` exists.

Supported add-on architectures are `aarch64` and `amd64`. The pinned Home Assistant base-image index does not provide Arm v7 or Arm v6 variants, so `armv7` and `armhf` are not advertised.

When the UPS initiates a shutdown, the app uses its default Supervisor API permission (`hassio_api: true`) to request an orderly HA OS host shutdown. See `DOCS.md` for the behavior and failure handling.

## Safe host actions

Use the MQTT-discovered **Safe Host Shutdown** button for manual HA OS shutdowns. It waits for the LiFePO4wered daemon to perform its normal cleanup and verifies `PI_RUNNING=0` before requesting host shutdown.

**Safe Host Reboot is intentionally unavailable.** The UPS can clear `PI_RUNNING` asynchronously between a userspace check and a reboot request, and the board exposes no atomic check-and-request interlock. Use the normal HA OS reboot control instead; this add-on will not advertise or accept a race-prone reboot command.

This Safe MQTT button is the only path that verifies `PI_RUNNING=0` before requesting a manual host action. Standard HA OS controls do not identify shutdown versus reboot, so the app force-stops the daemon to preserve the UPS state even after systemd or Supervisor confirms host teardown. Ordinary app restarts and updates use the same preservation path.

The button uses the retained lifecycle availability topic `<mqtt_topic_prefix>/<device_identifier>/lifecycle/availability`. It remains unavailable until the offline state and discovery document are acknowledged and its command topic is subscribed.

## Publish an update

1. Set `version` in `config.yaml`, update `CHANGELOG.md`, and push a branch named `release/<version>`.
2. In GitHub Actions, select **Build Add-on Image > Run workflow** and choose that branch.
3. On first publication, set the `lifepo4wered-pi` package visibility to **Public** so Supervisor can pull it without credentials.
4. Confirm the anonymous image check passes before merging the release branch into `main`. Use a new version for any change to a published image.

## Reproducible build inputs

The Dockerfile pins the Home Assistant base-image manifest by digest, fetches LiFePO4wered/Pi at commit `25e816145910af7cced5b8f2c61cb4512b8f2263`, and verifies the checkout before compiling. [`apk-packages.lock`](apk-packages.lock) records the complete direct and transitive APK artifact closure separately for `x86_64` and `aarch64`, including each artifact's SHA-256, followed by each architecture's complete expected final package manifest. The build downloads only those filenames, verifies every hash, and installs them with `apk add --no-network`; no live `APKINDEX` participates in dependency selection. CI builds and runs both declared platforms, then compares `apk info -v` to the corresponding reviewed manifest in that lock.

This is deliberately not described as a fully immutable Alpine snapshot: Alpine's public v3.24 artifact URLs do not provide a supported historical snapshot service for this image. Artifact replacement or removal fails the recorded SHA-256 check (or download) rather than silently changing the package set; rebuilding then requires a reviewed lock refresh. The pinned base image and vendor commit also remain available from their registries/remotes as build-time availability requirements.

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
