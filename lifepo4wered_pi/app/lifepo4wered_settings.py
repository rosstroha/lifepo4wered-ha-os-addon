"""Import UPS settings into Home Assistant and apply only manual overrides."""

import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.request import Request, urlopen

from lifepo4wered_bridge import parse_cli_dump

MODES = ("off", "vbat", "vbat_smart", "vin", "vin_smart", "no_vin", "no_vin_smart")
REGISTERS = {
    "pi_boot_timeout_seconds": ("PI_BOOT_TO", 2550),
    "pi_shutdown_timeout_seconds": ("PI_SHDN_TO", 2550),
    "auto_boot_mode": ("AUTO_BOOT", len(MODES) - 1),
    "wake_time_minutes": ("WAKE_TIME", 65535),
}
RELOAD = "reload_ups_settings"


def cli(*args: str) -> str:
    program = os.getenv("LIFEPO4WERED_CLI_PATH", "/usr/local/bin/lifepo4wered-cli")
    timeout = os.getenv("LIFEPO4WERED_UPS_CONFIG_TIMEOUT_SECONDS", "5")
    seconds = int(timeout) if timeout.isdecimal() else 5
    if not 1 <= seconds <= 30:
        seconds = 5
    result = subprocess.run([program, *args], capture_output=True, text=True, check=True, timeout=seconds)
    return result.stdout.strip()


def read_settings() -> dict:
    values = parse_cli_dump(cli("get"))
    settings = {}
    for key, (register, maximum) in REGISTERS.items():
        value = values.get(register.lower())
        if value is None or not 0 <= value <= maximum:
            raise ValueError(f"Missing or invalid {register} reading")
        settings[key] = MODES[value] if register == "AUTO_BOOT" else value

    return settings


def supervisor(endpoint: str, payload: dict | None = None) -> dict:
    token = os.getenv("SUPERVISOR_TOKEN")
    if not token:
        raise RuntimeError("Supervisor token unavailable")

    request = Request(
        f"http://supervisor/addons/self/{endpoint}",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        data=json.dumps(payload).encode() if payload is not None else None,
    )
    with urlopen(request, timeout=2) as response:
        result = json.load(response)

    if result.get("result") != "ok":
        raise RuntimeError(f"Supervisor rejected {endpoint}")
    return result.get("data", {})


def save(path: Path, values: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(values), encoding="utf-8")
    temporary.replace(path)


def import_settings(snapshot: Path, baseline: Path, reload: bool) -> dict:
    # The public snapshot survives reinstall. Private state belongs to this install.
    first_read = not snapshot.exists()
    if reload or first_read:
        settings = read_settings()
        save(snapshot, settings)
    else:
        settings = json.loads(snapshot.read_text(encoding="utf-8"))

    # Use the saved options, not /data/options.json, which resolves !secret references.
    options = supervisor("info").get("options")
    if not options or bool(options.get(RELOAD)) != reload:
        raise RuntimeError("Supervisor options changed during UPS import")

    imported = {}
    for key in REGISTERS:
        value = options.get(key)
        if reload or value in (None, -1, "unchanged") or (not first_read and value == settings[key]):
            imported[key] = settings[key]

    updated = {**options, **imported, RELOAD: False}
    if updated != options:
        # If interrupted after the POST, recover from the snapshot on the next start.
        baseline.unlink(missing_ok=True)
        supervisor("options", {"options": updated})

    save(baseline, imported)
    print("Imported UPS settings. Refresh the app configuration to see them.", file=sys.stderr)
    return updated


def apply_settings(options: dict, snapshot: Path, baseline: Path) -> None:
    if options.get(RELOAD):
        import_settings(snapshot, baseline, reload=True)
        return

    if not baseline.exists():
        options = import_settings(snapshot, baseline, reload=False)

    # A displayed reading must never re-arm the wake timer or trigger a flash write.
    imported = json.loads(baseline.read_text(encoding="utf-8"))
    unchanged = {key: value for key, value in imported.items() if options.get(key) == value}
    writes = {}
    for key, (register, maximum) in REGISTERS.items():
        value = options.get(key)
        if key in unchanged or value in (None, -1, "unchanged"):
            continue
        if register == "AUTO_BOOT":
            value = MODES.index(value)
        if type(value) is not int or not 0 <= value <= maximum:
            raise ValueError(f"Invalid {key}")
        writes[register] = value

    if unchanged != imported:
        save(baseline, unchanged)

    for register, value in writes.items():
        cli("set", register, str(value))
        actual = cli("get", register)
        if actual not in (str(value), f"{register} = {value}"):
            raise RuntimeError(f"Readback mismatch for {register}: expected {value}, got {actual}")

    if writes and options.get("persist_to_flash"):
        cli("set", "CFG_WRITE", "0x46")


if __name__ == "__main__":
    try:
        apply_settings(
            json.loads(Path("/data/options.json").read_text(encoding="utf-8")),
            Path("/config/ups-snapshot.json"),
            Path("/data/ups-import.json"),
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"UPS configuration failed: {error}")
