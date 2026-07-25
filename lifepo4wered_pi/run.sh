#!/usr/bin/with-contenv bashio
set -euo pipefail

daemon_pid=""
bridge_pid=""
lifecycle_pid=""

host_is_stopping() {
  local supervisor_state
  local systemd_state

  if systemd_state="$(dbus-send --system --print-reply \
    --dest=org.freedesktop.systemd1 \
    /org/freedesktop/systemd1 \
    org.freedesktop.DBus.Properties.Get \
    string:org.freedesktop.systemd1.Manager \
    string:SystemState 2>/dev/null)" \
    && [[ "${systemd_state}" =~ string[[:space:]]+\"stopping\" ]]; then
    return 0
  fi

  if ! supervisor_state="$(curl --silent --show-error --max-time 2 \
    --header "Authorization: Bearer ${SUPERVISOR_TOKEN:-}" \
    http://supervisor/info 2>/dev/null)"; then
    return 1
  fi

  [[ "${supervisor_state}" == *"state: shutdown"* ]]
}

cleanup() {
  local status=$?
  trap - EXIT INT TERM

  if [ -n "${lifecycle_pid}" ] && kill -0 "${lifecycle_pid}" 2>/dev/null; then
    kill "${lifecycle_pid}" 2>/dev/null || true
    wait "${lifecycle_pid}" 2>/dev/null || true
  fi

  if [ -n "${bridge_pid}" ] && kill -0 "${bridge_pid}" 2>/dev/null; then
    kill "${bridge_pid}" 2>/dev/null || true
    wait "${bridge_pid}" 2>/dev/null || true
  fi

  if [ -n "${daemon_pid}" ] && kill -0 "${daemon_pid}" 2>/dev/null; then
    if host_is_stopping; then
      bashio::log.info "Host shutdown or reboot detected; stopping LiFePO4wered daemon gracefully"
      kill "${daemon_pid}" 2>/dev/null || true
    else
      # Avoid signaling PI shutdown on add-on restarts by forcing stop.
      kill -KILL "${daemon_pid}" 2>/dev/null || true
    fi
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

ups_config_changed="false"

get_register_value() {
  local register_key="$1"
  local strict_mode="${2:-true}"
  local cli_output
  local register_value

  if ! cli_output="$(/usr/local/bin/lifepo4wered-cli get "${register_key}" 2>&1)"; then
    if [ "${strict_mode}" = "true" ]; then
      bashio::log.fatal "Failed to read ${register_key}: ${cli_output}"
      exit 1
    fi
    bashio::log.warning "Unable to read ${register_key} for unmanaged-state logging: ${cli_output}"
    return 1
  fi

  register_value="$(printf '%s\n' "${cli_output}" | awk 'NF { print $NF; exit }')"
  if ! [[ "${register_value}" =~ ^-?[0-9]+$ ]]; then
    if [ "${strict_mode}" = "true" ]; then
      bashio::log.fatal "Unexpected ${register_key} readback output: ${cli_output}"
      exit 1
    fi
    bashio::log.warning "Unexpected ${register_key} output while logging unmanaged state: ${cli_output}"
    return 1
  fi

  echo "${register_value}"
}

log_unmanaged_register_state() {
  local option_key="$1"
  local register_key="$2"
  local option_value
  local actual_value

  option_value="$(optional_config_value "${option_key}")"
  if ! bashio::var.is_empty "${option_value}"; then
    return
  fi

  if actual_value="$(get_register_value "${register_key}" "false")"; then
    bashio::log.info "${option_key} is unset; using current ${register_key}=${actual_value} from device."
  fi
}

set_register_value() {
  local register_key="$1"
  local register_value="$2"
  local source_label="$3"
  local actual_value

  bashio::log.info "Applying ${register_key}=${register_value} (${source_label})"
  if ! /usr/local/bin/lifepo4wered-cli set "${register_key}" "${register_value}"; then
    bashio::log.fatal "Failed to set ${register_key} from ${source_label}"
    exit 1
  fi
  actual_value="$(get_register_value "${register_key}")"
  if [ "${actual_value}" != "${register_value}" ]; then
    bashio::log.fatal "Readback mismatch for ${register_key}: expected ${register_value}, got ${actual_value}"
    exit 1
  fi
  bashio::log.info "Confirmed ${register_key}=${actual_value}"

  ups_config_changed="true"
}

apply_integer_register() {
  local option_key="$1"
  local register_key="$2"
  local min_value="$3"
  local max_value="$4"
  local option_value

  option_value="$(optional_config_value "${option_key}")"
  if bashio::var.is_empty "${option_value}"; then
    return
  fi

  if ! [[ "${option_value}" =~ ^[0-9]+$ ]]; then
    bashio::log.fatal "Invalid ${option_key} value: ${option_value}. Expected non-negative integer."
    exit 1
  fi

  if [ "${option_value}" -lt "${min_value}" ] || [ "${option_value}" -gt "${max_value}" ]; then
    bashio::log.fatal "Invalid ${option_key} value: ${option_value}. Expected ${min_value}..${max_value}."
    exit 1
  fi

  set_register_value "${register_key}" "${option_value}" "${option_key}=${option_value}"
}

apply_timeout_register() {
  local option_key="$1"
  local register_key="$2"

  apply_integer_register "${option_key}" "${register_key}" "0" "2550"
}

apply_auto_boot_mode_register() {
  local option_key="$1"
  local auto_boot_mode
  local auto_boot_value

  auto_boot_mode="$(optional_config_value "${option_key}")"
  if bashio::var.is_empty "${auto_boot_mode}"; then
    return
  fi

  case "${auto_boot_mode}" in
    off)
      auto_boot_value="0"
      ;;
    vbat)
      auto_boot_value="1"
      ;;
    vbat_smart)
      auto_boot_value="2"
      ;;
    vin)
      auto_boot_value="3"
      ;;
    vin_smart)
      auto_boot_value="4"
      ;;
    no_vin)
      auto_boot_value="5"
      ;;
    no_vin_smart)
      auto_boot_value="6"
      ;;
    *)
      bashio::log.fatal "Invalid ${option_key} value: ${auto_boot_mode}"
      exit 1
      ;;
  esac

  set_register_value "AUTO_BOOT" "${auto_boot_value}" "${option_key}=${auto_boot_mode}"
}

persist_settings_if_requested() {
  local persist_config

  persist_config="$(bashio::config 'persist_to_flash')"
  if [ "${persist_config}" != "true" ]; then
    return
  fi

  if [ "${ups_config_changed}" != "true" ]; then
    bashio::log.warning "persist_to_flash is enabled but no UPS register changes were requested."
    return
  fi

  bashio::log.warning "Persisting LiFePO4wered settings to flash using CFG_WRITE=0x46."
  if ! /usr/local/bin/lifepo4wered-cli set "CFG_WRITE" "0x46"; then
    bashio::log.fatal "Failed to persist settings to flash with CFG_WRITE"
    exit 1
  fi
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

lifecycle_args=()

if [ "${mqtt_tls}" = "true" ]; then
  args+=(--mqtt-tls)
  lifecycle_args+=(--mqtt-tls)
fi

log_unmanaged_register_state "pi_boot_timeout_seconds" "PI_BOOT_TO"
log_unmanaged_register_state "pi_shutdown_timeout_seconds" "PI_SHDN_TO"
log_unmanaged_register_state "auto_boot_mode" "AUTO_BOOT"
log_unmanaged_register_state "wake_time_minutes" "WAKE_TIME"

apply_timeout_register "pi_boot_timeout_seconds" "PI_BOOT_TO"
apply_timeout_register "pi_shutdown_timeout_seconds" "PI_SHDN_TO"
apply_auto_boot_mode_register "auto_boot_mode"
apply_integer_register "wake_time_minutes" "WAKE_TIME" "0" "65535"
persist_settings_if_requested

bashio::log.info "Starting LiFePO4wered daemon"
/usr/local/sbin/lifepo4wered-daemon -f &
daemon_pid=$!

lifecycle_args+=(
  --daemon-pid "${daemon_pid}"
  --mqtt-host "${mqtt_host}"
  --mqtt-port "${mqtt_port}"
  --mqtt-username "${mqtt_username}"
  --mqtt-password "${mqtt_password}"
  --discovery-prefix "${mqtt_discovery_prefix}"
  --topic-prefix "${mqtt_topic_prefix}"
  --device-name "${device_name}"
  --device-identifier "${device_identifier}"
  --log-level "${log_level}"
)

bashio::log.info "Starting LiFePO4wered lifecycle controller"
python3 /usr/local/bin/lifepo4wered_lifecycle.py "${lifecycle_args[@]}" &
lifecycle_pid=$!

bashio::log.info "Starting LiFePO4wered bridge"
python3 /usr/local/bin/lifepo4wered_bridge.py "${args[@]}" &
bridge_pid=$!

set +e
wait -n "${bridge_pid}" "${lifecycle_pid}"
process_status=$?
set -e

exit "${process_status}"
