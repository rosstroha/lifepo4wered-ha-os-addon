#!/bin/sh
set -eu

write_ups_shutdown_handoff() {
  handoff_path="${LIFEPO4WERED_UPS_SHUTDOWN_HANDOFF_PATH:-}"
  handoff_nonce="${LIFEPO4WERED_UPS_SHUTDOWN_HANDOFF_NONCE:-}"
  case "${handoff_nonce}" in
    ""|*[!0123456789abcdef]*)
      printf '%s\n' 'CRITICAL: Cannot attribute UPS shutdown because the launcher handoff nonce is unavailable.' >&2
      exit 1
      ;;
  esac
  handoff_started="$(cut -d ' ' -f 1 /proc/uptime 2>/dev/null || python3 -c 'import time; print(time.monotonic())' 2>/dev/null || true)"
  case "${handoff_started}" in
    ""|*[!0123456789.]*)
      printf '%s\n' 'CRITICAL: Cannot timestamp the UPS shutdown handoff.' >&2
      exit 1
      ;;
  esac
  case "${handoff_path}" in
    ""|*'\n'*|*'\r'*)
      printf '%s\n' 'CRITICAL: Cannot create the UPS shutdown handoff marker.' >&2
      exit 1
      ;;
  esac
  handoff_temporary="${handoff_path}.tmp.$$"
  umask 077
  if ! printf '{"schema_version":1,"runtime_nonce":"%s","daemon_pid":%s,"handoff_started":%s}\n' \
    "${handoff_nonce}" "$$" "${handoff_started}" > "${handoff_temporary}" \
    || ! mv -f "${handoff_temporary}" "${handoff_path}"; then
    rm -f "${handoff_temporary}"
    printf '%s\n' 'CRITICAL: Cannot persist the authenticated UPS shutdown handoff.' >&2
    exit 1
  fi
}

if [ -z "${SUPERVISOR_TOKEN:-}" ]; then
  printf '%s\n' 'CRITICAL: Cannot request HA OS host shutdown because SUPERVISOR_TOKEN is unavailable.' >&2
  exit 1
fi

write_ups_shutdown_handoff

if ! curl \
  --fail \
  --silent \
  --show-error \
  --connect-timeout 5 \
  --max-time 15 \
  --request POST \
  --header "Authorization: Bearer ${SUPERVISOR_TOKEN}" \
  --header 'Content-Type: application/json' \
  --data '{}' \
  http://supervisor/host/shutdown; then
  printf '%s\n' 'CRITICAL: Supervisor host-shutdown request failed; it may have been rejected, timed out, or be unreachable.' >&2
  exit 1
fi

printf '%s\n' 'Supervisor accepted the UPS-initiated HA OS host-shutdown request.'
