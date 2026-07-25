# LiFePO4wered-Pi Home Assistant OS Add-on Safety Review

Date: 2026-07-24

## Scope

This review considers the add-on in the context for which it is intended:

- Home Assistant OS running on a Raspberry Pi.
- A LiFePO4wered/Pi or LiFePO4wered/Pi+ connected through the GPIO header.
- The vendor daemon and CLI running inside a Home Assistant add-on container rather than directly on the host OS.
- MQTT discovery and retained state used to expose the UPS to Home Assistant.

The telemetry portion of the add-on is useful, but the current implementation should not yet be considered the sole protection against abrupt power loss or filesystem corruption. The most important gaps are in the graceful-shutdown path between the UPS, the container, and the Home Assistant OS host.

## Primary Concerns

### 1. Critical: UPS shutdown requests do not shut down the HAOS host

The vendor daemon was designed to run directly on the operating system. When the board clears `PI_RUNNING` because of a button press, low battery, auto-shutdown, or watchdog event, the daemon executes a system shutdown command.

This add-on builds the daemon with `USE_SYSTEMD=0`, so its shutdown command is `/sbin/init 0`. That command runs inside the add-on container, not on the Home Assistant OS host. The add-on also has no Supervisor API access configured. Therefore, the daemon has no effective path for asking HAOS to shut down.

Possible sequence:

1. The board requests shutdown by clearing `PI_RUNNING`.
2. The daemon detects it and attempts `/sbin/init 0` inside the container.
3. HAOS continues running because it never receives a shutdown request.
4. The board eventually reaches `PI_SHDN_TO` or `VBAT_MIN` and cuts power.
5. HAOS may still be writing to its database or filesystem when power is removed.

Relevant local files:

- [`lifepo4wered_pi/Dockerfile`](lifepo4wered_pi/Dockerfile#L22)
- [`lifepo4wered_pi/config.yaml`](lifepo4wered_pi/config.yaml#L11)
- [`lifepo4wered_pi/run.sh`](lifepo4wered_pi/run.sh#L269)

The correct integration point is the authenticated Home Assistant Supervisor host-shutdown endpoint, `POST /host/shutdown`, or another Supervisor-supported mechanism that produces an orderly host shutdown.

### 2. Critical: host shutdown is not communicated back to the UPS

The vendor daemon normally writes `PI_RUNNING=0` during its clean termination. That tells the board that the host is shutting down and allows the board to detect shutdown completion before removing output power. It also saves host time to the board's RTC when available.

The add-on cleanup handler deliberately sends `SIGKILL` to the daemon so that an ordinary add-on restart is not mistaken for a Raspberry Pi shutdown. This solves the restart case, but an add-on stop and an HAOS shutdown both look like container termination. During a real host shutdown, the daemon is still killed without running its normal cleanup path.

Consequences can include:

- The board never being told that the host is shutting down.
- The UPS continuing to power a Raspberry Pi that has halted.
- RTC synchronization not being completed.
- Incorrect `PI_RUNNING` state across shutdown and reboot transitions.

Relevant code: [`lifepo4wered_pi/run.sh`](lifepo4wered_pi/run.sh#L7).

The add-on needs an explicit state machine that distinguishes at least:

- Add-on restart or update.
- Add-on failure.
- Host reboot.
- Host shutdown.
- Shutdown initiated by the UPS.

### 3. High: UART shutdown-completion detection is not enabled or documented

The LiFePO4wered/Pi+ uses GPIO14/TX to determine when Linux has completed shutdown. During the shutdown state, the board waits for the UART TX line to stop being driven. The vendor installer enables the GPIO UART for this purpose.

Home Assistant OS leaves the UART disabled by default. The add-on documentation currently requires only I2C. I2C is sufficient for register access, but it is not sufficient for the board's preferred shutdown-completion detection.

Without working UART detection, the board falls back to a fixed `PI_SHDN_TO` hard-power cutoff. A longer timeout reduces risk but does not prove that HAOS has finished shutting down.

The documentation should require and verify:

- I2C enabled on GPIO2/GPIO3.
- UART enabled on GPIO14.
- No attached HAT or UART device holding TX high after shutdown.
- An end-to-end test demonstrating that power is removed only after HAOS finishes shutting down.

### 4. High: power management depends on MQTT and the telemetry bridge

The daemon does not start until after MQTT settings and credentials have been resolved and all configured UPS register operations have completed. If no MQTT host is available, the script exits before starting the daemon.

After startup, `run.sh` waits only for the Python MQTT bridge. If the bridge exits, cleanup kills the daemon. If the daemon itself exits, the script does not detect or restart it while the bridge remains running.

This couples a safety-critical function to an optional telemetry transport:

- An MQTT outage during boot can prevent the daemon from setting `PI_RUNNING=1`.
- The board's default five-minute `PI_BOOT_TO` can then turn the Pi off.
- A bridge failure can disable UPS shutdown handling.
- A failed daemon can go unnoticed while MQTT telemetry continues.

Relevant code:

- [`lifepo4wered_pi/run.sh`](lifepo4wered_pi/run.sh#L198)
- [`lifepo4wered_pi/run.sh`](lifepo4wered_pi/run.sh#L269)
- [`lifepo4wered_pi/run.sh`](lifepo4wered_pi/run.sh#L277)

The daemon should start as early as possible and be supervised independently. MQTT failure should affect telemetry only, never power management.

### 5. High: Raspberry Pi 4 and 5 installations can exceed the UPS power budget

The LiFePO4wered/Pi+ is rated for 2 A continuous output with an appropriate 18650 battery. This limit includes the Raspberry Pi and everything powered from it.

Home Assistant installations commonly add:

- USB SSD storage.
- Zigbee, Z-Wave, Bluetooth, Thread, or other radio adapters.
- Cooling fans.
- Displays or other HATs.
- USB hubs and attached devices.

A Raspberry Pi 4 or 5 plus these loads can exceed 2 A or produce peaks that cause voltage sag, brownouts, or UPS shutdown. The manufacturer describes Raspberry Pi 5 support as conditional on limited USB load.

Battery choice also matters:

- The 18650 options support up to 2 A continuous load on battery.
- The 14500 option supports only approximately 0.75 A on battery.
- The manufacturer states that the 14500 option does not support Raspberry Pi 4.

The add-on documentation should require users to calculate or measure total load and should strongly distinguish supported battery options.

### 6. High: communication failures can leave stale state marked online

The bridge publishes retained MQTT state and an `online` availability value. When a CLI polling iteration fails, the exception is logged, but availability remains online and the previous retained state remains visible in Home Assistant.

This can make a failed or disconnected UPS appear healthy.

The communication-problem blueprint also expects the I2C register-version sensor to become `-2`. In practice, the CLI returns a failure status when it reads `-2`, and `run_cli_get()` raises an exception before the value is published. Therefore, the blueprint's `-2` trigger is unlikely to receive the state it expects.

Relevant files:

- [`lifepo4wered_pi/app/lifepo4wered_bridge.py`](lifepo4wered_pi/app/lifepo4wered_bridge.py#L204)
- [`lifepo4wered_pi/app/lifepo4wered_bridge.py`](lifepo4wered_pi/app/lifepo4wered_bridge.py#L396)
- [`blueprints/automation/lifepo4wered/ups_communication_problem_notification.yaml`](blueprints/automation/lifepo4wered/ups_communication_problem_notification.yaml#L54)

The bridge should publish explicit communication health, last-success time, and unavailable/offline state after a bounded number of consecutive failures.

### 7. Medium: flash is rewritten on every add-on startup

When a managed setting is configured, `set_register_value()` always writes it and sets `ups_config_changed=true`; it does not first compare the requested value with the current value. If `persist_to_flash` is enabled, every add-on start therefore issues `CFG_WRITE=0x46`, even when the effective configuration did not change.

This creates unnecessary flash wear. It also increases the chance that an untested or inappropriate configuration becomes permanent. The manufacturer explicitly warns that writing a bad configuration to flash can make the device unusable.

Relevant code:

- [`lifepo4wered_pi/run.sh`](lifepo4wered_pi/run.sh#L84)
- [`lifepo4wered_pi/run.sh`](lifepo4wered_pi/run.sh#L178)

The add-on should read before writing, mark the configuration changed only when values differ, and issue `CFG_WRITE` only for an actual change.

### 8. Medium: timeout descriptions are inaccurate and could lead to unsafe settings

The user-facing descriptions currently say:

- `PI_BOOT_TO` is a timeout before auto-boot after external power returns.
- `PI_SHDN_TO` is a timeout before shutdown after external power is lost.

The actual meanings are:

- `PI_BOOT_TO` is the maximum time the board waits for the daemon to report that the host completed boot. When it expires, the board turns power off.
- `PI_SHDN_TO` is the final hard-power cutoff after the board has entered the shutdown state and shutdown completion was not detected.
- `AUTO_SHDN_TIME`, which is not currently exposed, is the delay after external power disappears before shutdown is requested.

Relevant file: [`lifepo4wered_pi/translations/en.yaml`](lifepo4wered_pi/translations/en.yaml#L35).

The schema also allows `0`, which disables the applicable timeout. That can be useful, but it should have an explicit warning because a failed boot or shutdown could then remain powered indefinitely.

### 9. Medium: the direct USB-C update workflow needs qualification

The current update workaround recommends powering the Raspberry Pi directly through USB-C instead of through the UPS output.

The manufacturer recommends supplying external power through the LiFePO4wered/Pi+ input so that the board retains control over Raspberry Pi power. The board has a bidirectional load switch that provides some protection when its battery is installed, but powering the Pi separately:

- Prevents normal UPS power control.
- Can cause back-powering concerns.
- Can damage the LiFePO4wered/Pi+ if the board remains attached while its battery is absent.
- Is especially risky with powered USB hubs that back-feed the Pi.

Relevant documentation: [`README.md`](README.md#L41).

The workaround should either provide a manufacturer-verified isolation procedure for the exact board revision or be replaced with instructions to use stable power at the UPS input, a charged battery, and a verified safe shutdown configuration.

### 10. Medium: builds are not reproducible

The Dockerfile uses both an unpinned Home Assistant base image and an unpinned clone of the upstream vendor repository:

- `ghcr.io/home-assistant/base:latest`
- `git clone --depth 1 https://github.com/xorbit/LiFePO4wered-Pi.git`

Two local builds of the same add-on version can therefore contain different code. An upstream change, package change, or compromised dependency could alter power-management behavior without an add-on version change.

Relevant file: [`lifepo4wered_pi/Dockerfile`](lifepo4wered_pi/Dockerfile#L1).

The base image and upstream source should be pinned to reviewed versions or immutable commit identifiers.

### 11. Lower priority: platform metadata and confinement are broader than necessary

The add-on declares `amd64`, `aarch64`, `armv7`, and `armhf`, even though it is documented for a GPIO-connected Raspberry Pi and hardcodes `/dev/i2c-1`. It also disables AppArmor entirely.

This can expose the add-on on incompatible HAOS machines and removes confinement beyond what appears necessary for access to the mapped I2C device.

Relevant file: [`lifepo4wered_pi/config.yaml`](lifepo4wered_pi/config.yaml#L6).

A Raspberry Pi machine restriction, runtime hardware validation, and a minimal AppArmor policy would reduce unsupported installations and security exposure.

## Additional Physical and Electrical Concerns

These limitations come primarily from the hardware but should be documented because the add-on makes the combination appear turnkey.

### Power source and wiring

- A quality 3 A input supply is recommended at high load.
- Thin or poor-quality USB cables can cause enough voltage drop to limit charging or discharge the battery while external power is present.
- At high load, direct wiring to the board's VIN pads may perform better, but it requires appropriate wire gauge, polarity, and electrical skill.
- The Raspberry Pi's own power input should normally remain disconnected while the UPS is attached.

### Thermal design

- The 2 A characterization was performed in open air at room temperature.
- A Pi, SSD, radios, UPS converter, and battery enclosed together can accumulate substantial heat.
- High input voltages increase converter heat.
- The board's electrical-characteristic ratings are generally specified from 0 °C to 50 °C.
- Some supplied cells should not be charged below 0 °C.

### Battery safety

- Only a 1S, 3.2 V LiFePO4 battery is supported.
- Other lithium chemistries and higher-voltage packs must not be connected.
- The battery connection has no reverse-polarity protection.
- The BAT pads are not short-circuit or over-discharge protected and should not power external loads.
- The board remains energized whenever a battery is connected.
- The battery is required for proper operation, even when external power is available.

### Other HATs and peripherals

- Other I2C devices can interfere, especially HATs that add inappropriate pull-up resistors.
- UART-connected devices that hold GPIO14/TX high can prevent shutdown-completion detection.
- The board supports I2C at 100 kHz maximum; changing the bus speed for another device may break communication.
- Powered hubs or peripherals that back-feed the Pi can interfere with power control and may damage some configurations.

### Mechanical and environmental concerns

- Pi 4 and Pi 5 cooling solutions may require a GPIO riser and careful clearance.
- The UPS and battery should be mechanically supported rather than relying on the GPIO header alone.
- The manufacturer notes that electrostatic discharge can reset the UPS controller and abruptly cut Pi power. This is particularly relevant in dry environments.
- The board should not be exposed to conductive surfaces, water, excessive heat, or easily shorted battery terminals.

## Situations the Add-on Could Cover but Does Not Yet

### Priority 0: complete the power-control contract

1. **UPS-initiated graceful host shutdown**
   - Detect the board's shutdown request.
   - Call the authenticated Supervisor host-shutdown API.
   - Keep the board powered until HAOS has actually completed shutdown.
   - Handle API rejection, timeout, and Supervisor unavailability safely.

2. **Host-initiated shutdown and reboot coordination**
   - Distinguish shutdown, reboot, add-on restart, and add-on update.
   - Maintain `PI_RUNNING` correctly for each case.
   - Avoid cutting power during an ordinary reboot or HAOS update.

3. **Independent daemon supervision**
   - Start the daemon before MQTT configuration.
   - Restart or fail loudly if the daemon exits.
   - Keep power management active when MQTT or Home Assistant Core is unavailable.

4. **End-to-end shutdown tests**
   - Physical button shutdown.
   - Low-battery shutdown.
   - External-power-loss shutdown.
   - Home Assistant host shutdown.
   - Host reboot.
   - HAOS update and database migration.
   - Add-on restart and update.
   - MQTT outage and I2C outage.

### Priority 1: outage and health automation

1. **Sustained-outage behavior using `AUTO_SHDN_TIME`**
   - Ignore brief power interruptions.
   - Request a clean host shutdown after a configurable outage duration.
   - Restore or auto-boot appropriately when power returns.

2. **Power-loss and restoration notifications**
   - Notify immediately or after a configurable hold period.
   - Report outage duration.
   - Clear the notification on restoration.
   - Escalate when battery voltage approaches a safe-shutdown threshold.

3. **Communication health**
   - Publish a dedicated problem binary sensor.
   - Track consecutive polling failures.
   - Publish last successful I2C read time and data age.
   - Mark all dependent entities unavailable when data is stale.
   - Detect and report a dead daemon independently of bridge health.

4. **Power-budget monitoring**
   - Warn when `IOUT` is near the 2 A continuous limit.
   - Detect VIN sag or a source that cannot maintain the battery.
   - Detect a battery that is discharging despite external power being present.
   - Warn about repeated brownout-like or boot/shutdown cycles.

5. **Battery condition and runtime estimates**
   - Estimate remaining runtime from voltage and measured load, with clear accuracy limitations.
   - Track discharge time and voltage sag over successive outages.
   - Warn when apparent capacity or performance degrades.

### Priority 2: advanced hardware capabilities

1. **Hardware watchdog support**
   - Expose `WATCHDOG_CFG` and `WATCHDOG_GRACE` carefully.
   - Feed `WATCHDOG_TIMER` only after a meaningful health check of Home Assistant or the host.
   - Coordinate watchdog shutdown with Supervisor and auto-boot.

2. **Absolute RTC wake scheduling**
   - Expose `RTC_WAKE_TIME` in addition to relative `WAKE_TIME`.
   - Coordinate it with HAOS time, NTP, shutdown, and missed-wake behavior.

3. **Complete auto-boot behavior**
   - Consider `AUTO_BOOT_VIN_SMART2`, supported by the current Pi+ product brief but absent from the add-on options.
   - Document which mode fits unattended Home Assistant recovery.

4. **Firmware/register capability detection**
   - Read `I2C_REG_VER` before applying configuration.
   - Expose only settings supported by the connected product revision.
   - Avoid preventing daemon startup because an unsupported optional register was configured.

5. **Safe configuration persistence**
   - Show current, desired, and persisted state separately.
   - Apply changes in RAM first.
   - Require deliberate confirmation before flash persistence.
   - Avoid repeated flash writes when the configuration is unchanged.

6. **Update safety mode**
   - Verify external power and battery condition before an HAOS update.
   - Prevent the board's hard timeout from interrupting an active update or offline database migration.
   - Restore the normal timeout after the update finishes.
   - Fail safely if external power disappears during the update.

## Recommended Implementation Order

1. Replace the container-local shutdown command with a Supervisor host-shutdown integration.
2. Design and test correct `PI_RUNNING` handling for add-on restart, host reboot, and host shutdown.
3. Start and supervise the vendor daemon independently of MQTT.
4. Require and document UART setup and verify shutdown completion physically.
5. Make telemetry stale/unavailable on I2C failure and repair the communication blueprint.
6. Correct the timeout descriptions and update-safety documentation.
7. Avoid redundant register and flash writes.
8. Add sustained-outage policy and power-loss notifications.
9. Add load, input-sag, and battery-condition warnings.
10. Pin the base image and vendor source, narrow supported machines, and restore confinement.

## Minimum Acceptance Tests Before Treating It as a UPS

The following should be demonstrated on the actual Raspberry Pi and LiFePO4wered board rather than only unit-tested:

- Holding the UPS power button causes HAOS to shut down cleanly before output power is removed.
- Crossing `VBAT_SHDN` causes the same clean shutdown path.
- A short outage does not shut the host down when a delay is configured.
- A sustained outage does shut the host down and does not cut power early.
- Power restoration produces the intended auto-boot behavior.
- `ha host shutdown` leaves the board and Pi in the intended powered-off state.
- `ha host reboot` completes without the board cutting power during boot.
- An HAOS update completes successfully under realistic storage and database load.
- Restarting or updating only the add-on does not cause a host shutdown.
- MQTT being unavailable does not disable the vendor daemon.
- I2C failure produces unavailable entities and a reliable alert rather than stale healthy state.
- The measured peak and sustained load, including SSD, radios, and fan, stays safely below the board's limit on both external and battery power.

## References

- [LiFePO4wered/Pi+ Product Brief, revision 13, 2024-02-01](https://lifepo4wered.com/files/LiFePO4wered-Pi+-Product-Brief.pdf)
- [LiFePO4wered/Pi+ product page](https://lifepo4wered.com/lifepo4wered-pi+.html)
- [Upstream LiFePO4wered-Pi host software](https://github.com/xorbit/LiFePO4wered-Pi)
- [Home Assistant app configuration](https://developers.home-assistant.io/docs/add-ons/configuration/)
- [Home Assistant app communication and Supervisor API access](https://developers.home-assistant.io/docs/add-ons/communication/)
- [Home Assistant Supervisor API endpoints](https://developers.home-assistant.io/docs/api/supervisor/endpoints/)
