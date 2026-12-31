#!/usr/bin/with-contenv bashio
set -euo pipefail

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

lifepo4wered_cli="${LIFEPO4WERED_CLI_PATH:-/usr/local/bin/lifepo4wered-cli}"

ups_config_timeout_seconds() {
  local configured_timeout="${LIFEPO4WERED_UPS_CONFIG_TIMEOUT_SECONDS:-5}"
  if ! [[ "${configured_timeout}" =~ ^[0-9]+$ ]] \
    || [ "${configured_timeout}" -lt 1 ] \
    || [ "${configured_timeout}" -gt 30 ]; then
    configured_timeout="5"
  fi
  echo "${configured_timeout}"
}

ups_config_changed="false"

get_register_value() {
  local register_key="$1"
  local cli_output
  local register_value
  local command_timeout

  command_timeout="$(ups_config_timeout_seconds)"

  if ! cli_output="$(timeout -t "${command_timeout}" "${lifepo4wered_cli}" get "${register_key}" 2>&1)"; then
    bashio::log.fatal "Failed to read ${register_key}: ${cli_output}"
    exit 1
  fi

  register_value="$(printf '%s\n' "${cli_output}" | awk 'NF { print $NF; exit }')"
  if ! [[ "${register_value}" =~ ^-?[0-9]+$ ]]; then
    bashio::log.fatal "Unexpected ${register_key} readback output: ${cli_output}"
    exit 1
  fi

  echo "${register_value}"
}

set_register_value() {
  local register_key="$1"
  local register_value="$2"
  local source_label="$3"
  local actual_value
  local command_timeout

  bashio::log.info "Applying ${register_key}=${register_value} (${source_label})"
  command_timeout="$(ups_config_timeout_seconds)"
  if ! timeout -t "${command_timeout}" "${lifepo4wered_cli}" set "${register_key}" "${register_value}"; then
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
  if ! timeout -t "$(ups_config_timeout_seconds)" "${lifepo4wered_cli}" set "CFG_WRITE" "0x46"; then
    bashio::log.fatal "Failed to persist settings to flash with CFG_WRITE"
    exit 1
  fi
}

emit_mqtt_args() {
  local mqtt_host
  local mqtt_port
  local mqtt_username
  local mqtt_password
  local mqtt_tls
  local poll_interval
  local mqtt_discovery_prefix
  local mqtt_topic_prefix
  local device_name
  local device_identifier
  local include_variables
  local log_level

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
    bashio::log.warning "MQTT metadata is unavailable; retrying MQTT workers while power supervision remains active."
    return 1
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

  printf '%s\0' \
    "${mqtt_host}" "${mqtt_port}" "${mqtt_username}" "${mqtt_password}" "${mqtt_tls}" \
    "${poll_interval}" "${mqtt_discovery_prefix}" "${mqtt_topic_prefix}" "${device_name}" \
    "${device_identifier}" "${include_variables}" "${log_level}"
}

apply_startup_configuration() {
  apply_integer_register "pi_boot_timeout_seconds" "PI_BOOT_TO" "0" "2550"
  apply_integer_register "pi_shutdown_timeout_seconds" "PI_SHDN_TO" "0" "2550"
  apply_auto_boot_mode_register "auto_boot_mode"
  apply_integer_register "wake_time_minutes" "WAKE_TIME" "0" "65535"
  persist_settings_if_requested
}

case "${1:-}" in
  --mqtt-args)
    emit_mqtt_args
    ;;
  --apply-ups-config)
    apply_startup_configuration
    ;;
  "")
    supervisor_program="${LIFEPO4WERED_SUPERVISOR_PROGRAM:-/usr/local/bin/lifepo4wered_supervisor.py}"
    run_script="${LIFEPO4WERED_RUN_SCRIPT:-$0}"
    bashio::log.info "Starting supervised LiFePO4wered runtime before MQTT/config preflight"
    exec python3 "${supervisor_program}" \
      --mqtt-config-program "${run_script}" \
      --startup-config-program "${run_script}"
    ;;
  *)
    bashio::log.fatal "Unknown run.sh mode: $1"
    exit 2
    ;;
esac
