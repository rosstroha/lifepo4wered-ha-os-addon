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

case "${1:-}" in
  --mqtt-args)
    emit_mqtt_args
    ;;
  --apply-ups-config)
    exec python3 /usr/local/bin/lifepo4wered_settings.py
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
