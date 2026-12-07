#!/usr/bin/env bash
# proxy.sh — Self-contained proxy switch backend for Omarchy bar & terminal
# Optional terminal use: source ~/.config/omarchy/plugins/shicdev.proxy-switch/proxy.sh
# Direct CLI use:        proxy.sh {on [host port]|off|toggle|status|state|address|set-address <host> <port>|clear-address|edit-config [host port]|ip}

PROXY_CONFIG_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/proxy-switch/env"
PROXY_STATE="${XDG_STATE_HOME:-$HOME/.local/state}/proxy_on"
PROXY_ENV_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/environment.d/10-proxy.conf"
PROXY_VARS=(http_proxy https_proxy all_proxy no_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY)
PROXY_DEFAULT_NO_PROXY="localhost,127.0.0.1,::1,192.168.0.0/16,10.0.0.0/8,172.16.0.0/12,.local"

_proxy_log_warn() {
  printf '[shicdev.proxy-switch] WARN: %s\n' "$*" >&2
}

_proxy_log_err() {
  printf '[shicdev.proxy-switch] ERROR: %s\n' "$*" >&2
}

_proxy_run_desktop() {
  command -v "$1" >/dev/null 2>&1 || return 0
  local err
  if ! err=$("$@" 2>&1 >/dev/null); then
    err="${err//$'\n'/ }"
    _proxy_log_warn "Command '$*' failed${err:+: ${err:0:160}}"
  fi
}

_proxy_has_gsettings() {
  command -v gsettings >/dev/null 2>&1 \
    && gsettings list-schemas 2>/dev/null | grep -qx 'org.gnome.system.proxy'
}

_proxy_format_ignore_hosts() {
  local raw="${1:-$PROXY_DEFAULT_NO_PROXY}"
  local item out=""
  local -a items=()
  IFS=',' read -ra items <<<"$raw"
  for item in "${items[@]}"; do
    item="${item#"${item%%[![:space:]]*}"}"
    item="${item%"${item##*[![:space:]]}"}"
    [[ -n $item ]] || continue
    [[ $item == .* ]] && item="*$item"
    item="${item//\\/\\\\}"
    item="${item//\'/\\\'}"
    out+="${out:+, }'$item'"
  done
  printf '[%s]' "$out"
}

_proxy_gsettings_on() {
  _proxy_has_gsettings || return 0
  local g_host="$PROXY_HOST"
  if [[ $g_host == \[*\] ]]; then
    g_host="${g_host:1:${#g_host}-2}"
  fi
  local ignore_hosts
  ignore_hosts="$(_proxy_format_ignore_hosts "$PROXY_NO_PROXY")"

  _proxy_run_desktop gsettings set org.gnome.system.proxy.http host "'$g_host'"
  _proxy_run_desktop gsettings set org.gnome.system.proxy.http port "$PROXY_PORT"
  _proxy_run_desktop gsettings set org.gnome.system.proxy.https host "'$g_host'"
  _proxy_run_desktop gsettings set org.gnome.system.proxy.https port "$PROXY_PORT"
  _proxy_run_desktop gsettings set org.gnome.system.proxy.socks host "'$g_host'"
  _proxy_run_desktop gsettings set org.gnome.system.proxy.socks port "$PROXY_PORT"
  _proxy_run_desktop gsettings set org.gnome.system.proxy ignore-hosts "$ignore_hosts"
  _proxy_run_desktop gsettings set org.gnome.system.proxy mode "'manual'"
}

_proxy_gsettings_off() {
  _proxy_has_gsettings || return 0
  _proxy_run_desktop gsettings set org.gnome.system.proxy mode "'none'"
}

_proxy_is_valid_host() {
  local host="${1:-}"
  [[ -n $host ]] || return 1
  if [[ $host == \[*\] ]]; then
    [[ $host =~ ^\[[0-9A-Fa-f:]{2,45}\]$ && $host == *:* ]]
    return $?
  fi
  (( ${#host} <= 253 )) || return 1
  [[ $host != -* && $host != .* && $host != *. && $host != *..* ]] || return 1
  [[ $host =~ ^[A-Za-z0-9._-]+$ ]]
}

_proxy_is_valid_port() {
  local port="${1:-}"
  [[ $port =~ ^[1-9][0-9]{0,4}$ ]] || return 1
  (( 10#$port >= 1 && 10#$port <= 65535 ))
}

_proxy_load_config() {
  PROXY_HOST=""
  PROXY_PORT=""
  PROXY_NO_PROXY="$PROXY_DEFAULT_NO_PROXY"

  if [[ -r $PROXY_CONFIG_FILE ]]; then
    local line key val
    while IFS= read -r line || [[ -n $line ]]; do
      line="${line%$'\r'}"
      line="${line#"${line%%[![:space:]]*}"}"
      [[ -z $line || $line == \#* || $line != *=* ]] && continue
      key="${line%%=*}"
      val="${line#*=}"
      key="${key%"${key##*[![:space:]]}"}"
      val="${val#"${val%%[![:space:]]*}"}"
      val="${val%"${val##*[![:space:]]}"}"
      if [[ $val == \"*\" && ${#val} -ge 2 ]]; then
        val="${val:1:${#val}-2}"
      elif [[ $val == \'*\' && ${#val} -ge 2 ]]; then
        val="${val:1:${#val}-2}"
      fi
      case "$key" in
        PROXY_HOST) PROXY_HOST="$val" ;;
        PROXY_PORT) PROXY_PORT="$val" ;;
        PROXY_NO_PROXY) [[ -n $val ]] && PROXY_NO_PROXY="$val" ;;
      esac
    done <"$PROXY_CONFIG_FILE"
  fi

  # Fallback for upgrades where proxy is already active via 10-proxy.conf before env exists.
  if [[ -z $PROXY_HOST && -z $PROXY_PORT && -f $PROXY_STATE && -r $PROXY_ENV_FILE ]]; then
    local active_url host_port
    active_url=$(sed -n 's/^http_proxy=http:\/\///p' "$PROXY_ENV_FILE" | head -n 1)
    host_port="${active_url%/}"
    if [[ $host_port == \[*\]*:* ]]; then
      PROXY_HOST="${host_port%:*}"
      PROXY_PORT="${host_port##*:}"
    elif [[ $host_port == *:* ]]; then
      PROXY_HOST="${host_port%:*}"
      PROXY_PORT="${host_port##*:}"
    fi
  fi
}

_proxy_save_config() {
  local host="${1:-}"
  local port="${2:-}"
  local no_proxy_val="${3:-$PROXY_DEFAULT_NO_PROXY}"
  local dir tmp
  dir="$(dirname "$PROXY_CONFIG_FILE")"
  if ! mkdir -p "$dir" || ! tmp="$(mktemp "$dir/.env.XXXXXX")"; then
    _proxy_log_err "Failed to prepare config file $PROXY_CONFIG_FILE."
    return 1
  fi
  if ! cat >"$tmp" <<EOF || ! mv "$tmp" "$PROXY_CONFIG_FILE"; then
# Proxy Switch configuration
PROXY_HOST=$host
PROXY_PORT=$port
PROXY_NO_PROXY=$no_proxy_val
EOF
    rm -f "$tmp"
    _proxy_log_err "Failed to write config file $PROXY_CONFIG_FILE."
    return 1
  fi
}

_proxy_has_valid_config() {
  _proxy_is_valid_host "$PROXY_HOST" && _proxy_is_valid_port "$PROXY_PORT"
}

_proxy_export() {
  local h="http://$PROXY_HOST:$PROXY_PORT"
  local s="socks5://$PROXY_HOST:$PROXY_PORT"
  export http_proxy="$h" https_proxy="$h" all_proxy="$s" no_proxy="$PROXY_NO_PROXY"
  export HTTP_PROXY="$h" HTTPS_PROXY="$h" ALL_PROXY="$s" NO_PROXY="$PROXY_NO_PROXY"
}

_proxy_sync_env() {
  if [[ -f $PROXY_STATE ]] && _proxy_has_valid_config; then
    _proxy_export
  else
    unset "${PROXY_VARS[@]}"
  fi
}

_proxy_write_env_file() {
  local h="http://$PROXY_HOST:$PROXY_PORT"
  local s="socks5://$PROXY_HOST:$PROXY_PORT"
  local dir tmp
  dir="$(dirname "$PROXY_ENV_FILE")"
  if ! mkdir -p "$dir" || ! tmp="$(mktemp "$dir/.10-proxy.conf.XXXXXX")"; then
    _proxy_log_err "Failed to prepare environment file $PROXY_ENV_FILE."
    return 1
  fi
  if ! cat >"$tmp" <<EOF || ! mv "$tmp" "$PROXY_ENV_FILE"; then
# Persistent proxy environment for terminal, user services, and GUI launches.
http_proxy=$h
https_proxy=$h
all_proxy=$s
no_proxy=$PROXY_NO_PROXY
HTTP_PROXY=$h
HTTPS_PROXY=$h
ALL_PROXY=$s
NO_PROXY=$PROXY_NO_PROXY
EOF
    rm -f "$tmp"
    _proxy_log_err "Failed to write environment file $PROXY_ENV_FILE."
    return 1
  fi
}

proxy_set_address() {
  local host="${1:-}"
  local port="${2:-}"
  if ! _proxy_is_valid_host "$host" || ! _proxy_is_valid_port "$port"; then
    _proxy_log_err "Invalid proxy address (expected host and port 1-65535)."
    return 1
  fi
  _proxy_load_config
  PROXY_HOST="$host"
  PROXY_PORT="$port"
  _proxy_save_config "$PROXY_HOST" "$PROXY_PORT" "$PROXY_NO_PROXY"
}

proxy_clear_address() {
  _proxy_load_config
  PROXY_HOST=""
  PROXY_PORT=""
  _proxy_save_config "" "" "$PROXY_NO_PROXY"
}

proxy_edit_config() {
  if (( $# >= 2 )); then
    proxy_set_address "$1" "$2" || return 1
  elif [[ ! -f $PROXY_CONFIG_FILE ]]; then
    _proxy_load_config
    _proxy_save_config "$PROXY_HOST" "$PROXY_PORT" "$PROXY_NO_PROXY" || return 1
  fi

  if command -v omarchy-launch-editor >/dev/null 2>&1; then
    omarchy-launch-editor "$PROXY_CONFIG_FILE" || {
      _proxy_log_err "Failed to open $PROXY_CONFIG_FILE with omarchy-launch-editor."
      return 1
    }
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$PROXY_CONFIG_FILE" >/dev/null 2>&1 &
  else
    _proxy_log_err "No default editor launcher found (omarchy-launch-editor or xdg-open)."
    return 1
  fi
}

proxy_address() {
  _proxy_load_config
  if _proxy_has_valid_config; then
    printf '%s:%s\n' "$PROXY_HOST" "$PROXY_PORT"
  fi
}

proxy_state() {
  _proxy_load_config
  if [[ -f $PROXY_STATE ]]; then
    printf 'on\n'
  else
    printf 'off\n'
  fi
  if _proxy_has_valid_config; then
    printf '%s:%s\n' "$PROXY_HOST" "$PROXY_PORT"
  else
    printf '\n'
  fi
}

proxy_on() {
  _proxy_load_config
  if (( $# >= 2 )); then
    local host="$1"
    local port="$2"
    if ! _proxy_is_valid_host "$host" || ! _proxy_is_valid_port "$port"; then
      _proxy_log_err "Invalid proxy address (expected host and port 1-65535)."
      return 1
    fi
    PROXY_HOST="$host"
    PROXY_PORT="$port"
    _proxy_save_config "$PROXY_HOST" "$PROXY_PORT" "$PROXY_NO_PROXY" || return 1
  fi

  if ! _proxy_has_valid_config; then
    _proxy_log_err "Proxy address is not configured ($PROXY_CONFIG_FILE)."
    return 1
  fi

  _proxy_write_env_file || return 1
  if ! mkdir -p "$(dirname "$PROXY_STATE")" || ! touch "$PROXY_STATE"; then
    _proxy_log_err "Failed to create state file $PROXY_STATE."
    return 1
  fi
  _proxy_export

  _proxy_run_desktop systemctl --user daemon-reload
  _proxy_run_desktop systemctl --user import-environment "${PROXY_VARS[@]}"
  _proxy_run_desktop dbus-update-activation-environment --systemd "${PROXY_VARS[@]}"
  _proxy_gsettings_on

  echo "Proxy enabled (terminal + systemd GUI + GSettings): $PROXY_HOST:$PROXY_PORT"
}

proxy_off() {
  if ! rm -f "$PROXY_STATE" "$PROXY_ENV_FILE"; then
    _proxy_log_err "Failed to remove proxy state files."
    return 1
  fi
  unset "${PROXY_VARS[@]}"

  _proxy_run_desktop systemctl --user daemon-reload
  _proxy_run_desktop systemctl --user unset-environment "${PROXY_VARS[@]}"
  _proxy_gsettings_off

  echo "Proxy disabled (terminal + systemd GUI + GSettings)"
}

proxy_toggle() {
  if [[ -f $PROXY_STATE ]]; then
    proxy_off
  else
    proxy_on "$@"
  fi
}

proxy_ip() {
  local info err err_file out
  err_file="$(mktemp)" || {
    _proxy_log_err "Failed to allocate temporary stderr buffer."
    return 1
  }
  if ! info=$(curl -fsS -m 5 --max-filesize 65536 https://ipinfo.io/json 2>"$err_file"); then
    err=$(tr '\n' ' ' <"$err_file")
    rm -f "$err_file"
    _proxy_log_err "Exit IP lookup failed${err:+: ${err:0:160}}"
    return 1
  fi
  rm -f "$err_file"
  if command -v jq >/dev/null 2>&1; then
    out=$(jq -r '
      select(.ip != null and .ip != "") |
      ([.country, .city] | map(select(. != null and . != "")) | join(" ")) as $loc |
      if $loc != "" then "\(.ip) (\($loc))" else .ip end
    ' <<<"$info" 2>/dev/null)
  else
    out=$(sed -n 's/.*"ip"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' <<<"$info" | head -n 1)
  fi
  out="${out:0:80}"
  [[ -n $out ]] || {
    _proxy_log_err "Exit IP response did not contain an IP address."
    return 1
  }
  printf '%s\n' "$out"
}

proxy_status() {
  _proxy_load_config
  if _proxy_has_valid_config; then
    echo "Configured target: $PROXY_HOST:$PROXY_PORT"
  else
    echo "Configured target: (empty)"
  fi

  if [[ -n ${http_proxy:-} ]]; then
    echo "Terminal proxy:    ON ($http_proxy)"
  else
    echo "Terminal proxy:    OFF"
  fi

  local gui_proxy
  gui_proxy=$(systemctl --user show-environment 2>/dev/null | sed -n 's/^http_proxy=//p')
  if [[ -n $gui_proxy ]]; then
    echo "GUI proxy:         ON ($gui_proxy)"
  else
    echo "GUI proxy:         OFF"
  fi

  if _proxy_has_gsettings; then
    local g_mode g_host g_port
    g_mode=$(gsettings get org.gnome.system.proxy mode 2>/dev/null | tr -d "'")
    if [[ $g_mode == "manual" ]]; then
      g_host=$(gsettings get org.gnome.system.proxy.http host 2>/dev/null | tr -d "'")
      g_port=$(gsettings get org.gnome.system.proxy.http port 2>/dev/null)
      echo "GSettings proxy:   ON ($g_host:$g_port)"
    else
      echo "GSettings proxy:   OFF ($g_mode)"
    fi
  fi

  local info
  info=$(curl -fsS -m 8 --max-filesize 65536 https://ipinfo.io/json 2>/dev/null || true)
  if [[ -n $info ]] && command -v jq >/dev/null 2>&1; then
    jq -r '
      select(.ip != null and .ip != "") |
      "Exit IP:           \(.ip)\nLocation:          \([.country, .region, .city] | map(select(. != null and . != "")) | join(" "))\nISP:               \(.org // "Unknown")"
    ' <<<"$info"
  elif [[ -n $info ]]; then
    echo "Exit IP:           $(sed -n 's/.*"ip"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' <<<"$info" | head -n 1)"
  else
    echo "Exit IP:           lookup failed"
  fi
}

# Sync shell proxy environment with persisted state on load
_proxy_load_config
_proxy_sync_env

if [[ "${BASH_SOURCE[0]:-}" == "$0" ]]; then
  case "${1:-status}" in
    on)
      shift
      proxy_on "$@"
      ;;
    off) proxy_off ;;
    toggle)
      shift
      proxy_toggle "$@"
      ;;
    status) proxy_status ;;
    state) proxy_state ;;
    address) proxy_address ;;
    set-address)
      shift
      proxy_set_address "${1:-}" "${2:-}"
      ;;
    clear-address) proxy_clear_address ;;
    edit-config)
      shift
      proxy_edit_config "$@"
      ;;
    ip) proxy_ip ;;
    *)
      echo "Usage: $0 {on [host port]|off|toggle|status|state|address|set-address <host> <port>|clear-address|edit-config [host port]|ip}" >&2
      exit 1
      ;;
  esac
fi
