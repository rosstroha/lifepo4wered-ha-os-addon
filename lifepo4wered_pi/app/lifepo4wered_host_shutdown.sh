#!/bin/sh
set -eu

if [ -z "${SUPERVISOR_TOKEN:-}" ]; then
  printf '%s\n' 'CRITICAL: Cannot request HA OS host shutdown because SUPERVISOR_TOKEN is unavailable.' >&2
  exit 1
fi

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
