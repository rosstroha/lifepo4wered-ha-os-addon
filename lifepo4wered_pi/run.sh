#!/usr/bin/with-contenv bashio
set -euo pipefail

daemon_pid=""
bridge_pid=""

cleanup() {
  local status=$?
  trap - EXIT INT TERM

  if [ -n "${bridge_pid}" ] && kill -0 "${bridge_pid}" 2>/dev/null; then
    kill "${bridge_pid}" 2>/dev/null || true
    wait "${bridge_pid}" 2>/dev/null || true
  fi

  if [ -n "${daemon_pid}" ] && kill -0 "${daemon_pid}" 2>/dev/null; then
    # Avoid signaling PI shutdown on add-on restarts by forcing stop.
    kill -KILL "${daemon_pid}" 2>/dev/null || true
    wait "${daemon_pid}" 2>/dev/null || true
  fi

  exit "${status}"
}

trap cleanup EXIT INT TERM

optional_config_value() {
  local key="$1"
  local value
  value="$(bashio::config "${key}")"
  if [ "${value}" = "null" ]; then
    echo ""
    return
  fi
  echo "${value}"
}

mqtt_host="$(optional_config_value 'mqtt_host')"
mqtt_port="$(optional_config_value 'mqtt_port')"
mqtt_username="$(optional_config_value 'mqtt_username')"
mqtt_password="$(optional_config_value 'mqtt_password')"
mqtt_tls="$(bashio::config 'mqtt_tls')"

if bashio::var.is_empty "${mqtt_host}"; then
  mqtt_host="$(bashio::services mqtt 'host' || true)"
fi
if bashio::var.is_empty "${mqtt_port}" || [ "${mqtt_port}" = "0" ]; then
  mqtt_port="$(bashio::services mqtt 'port' || true)"
fi
if bashio::var.is_empty "${mqtt_username}"; then
  mqtt_username="$(bashio::services mqtt 'username' || true)"
fi
if bashio::var.is_empty "${mqtt_password}"; then
  mqtt_password="$(bashio::services mqtt 'password' || true)"
fi
if [ "${mqtt_tls}" != "true" ]; then
  mqtt_tls="$(bashio::services mqtt 'ssl' || true)"
fi

if bashio::var.is_empty "${mqtt_host}"; then
  bashio::log.fatal "MQTT host is required. Configure mqtt_host or install an MQTT app."
  exit 1
fi
if bashio::var.is_empty "${mqtt_port}"; then
  mqtt_port="1883"
fi

poll_interval="$(bashio::config 'poll_interval_seconds')"
mqtt_discovery_prefix="$(bashio::config 'mqtt_discovery_prefix')"
mqtt_topic_prefix="$(bashio::config 'mqtt_topic_prefix')"
device_name="$(bashio::config 'device_name')"
device_identifier="$(bashio::config 'device_identifier')"
include_variables="$(bashio::config 'include_variables')"
if [ "${include_variables}" = "null" ]; then
  include_variables=""
fi
log_level="$(bashio::config 'log_level')"
log_level="${log_level^^}"

args=(
  --mqtt-host "${mqtt_host}"
  --mqtt-port "${mqtt_port}"
  --mqtt-username "${mqtt_username}"
  --mqtt-password "${mqtt_password}"
  --poll-interval "${poll_interval}"
  --discovery-prefix "${mqtt_discovery_prefix}"
  --topic-prefix "${mqtt_topic_prefix}"
  --device-name "${device_name}"
  --device-identifier "${device_identifier}"
  --include-variables "${include_variables}"
  --log-level "${log_level}"
)

if [ "${mqtt_tls}" = "true" ]; then
  args+=(--mqtt-tls)
fi

bashio::log.info "Starting LiFePO4wered daemon"
/usr/local/sbin/lifepo4wered-daemon -f &
daemon_pid=$!

bashio::log.info "Starting LiFePO4wered bridge"
python3 /usr/local/bin/lifepo4wered_bridge.py "${args[@]}" &
bridge_pid=$!

set +e
wait "${bridge_pid}"
bridge_status=$?
set -e

exit "${bridge_status}"
