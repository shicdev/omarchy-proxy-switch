#!/usr/bin/env bash
# proxy.sh — Self-contained proxy switch backend for Omarchy bar & terminal
# Optional terminal use: source ~/.config/omarchy/plugins/shicdev.proxy-switch/proxy.sh
# Direct CLI use:        proxy.sh {on [host port]|off|toggle|status|state|address|set-address <host> <port>|clear-address|edit-config [host port]|ip}

PROXY_CONFIG_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/proxy-switch/env"
PROXY_STATE="${XDG_STATE_HOME:-$HOME/.local/state}/proxy_on"
PROXY_GSETTINGS_STATE="${XDG_STATE_HOME:-$HOME/.local/state}/proxy-switch/gsettings.state"
PROXY_ENV_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/environment.d/90-shicdev-proxy-switch.conf"
PROXY_ENV_MARKER="# Managed by shicdev.proxy-switch"
PROXY_GSETTINGS_MARKER="# Managed by shicdev.proxy-switch (gsettings snapshot v1)"
PROXY_VARS=(http_proxy https_proxy all_proxy no_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY)
PROXY_GSETTINGS_KEYS=(
  "org.gnome.system.proxy.http host"
  "org.gnome.system.proxy.http port"
  "org.gnome.system.proxy.https host"
  "org.gnome.system.proxy.https port"
  "org.gnome.system.proxy.socks host"
  "org.gnome.system.proxy.socks port"
  "org.gnome.system.proxy ignore-hosts"
  "org.gnome.system.proxy mode"
)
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
  if [[ -z $out ]]; then
    printf '@as []'
  else
    printf '[%s]' "$out"
  fi
}

_proxy_is_managed_gsettings_key() {
  local candidate="$1"
  local entry
  for entry in "${PROXY_GSETTINGS_KEYS[@]}"; do
    [[ $entry == "$candidate" ]] && return 0
  done
  return 1
}

_proxy_gsettings_get() {
  local schema="$1"
  local key="$2"
  local val
  val=$(gsettings get "$schema" "$key" 2>/dev/null) || return 1
  [[ -n $val && $val != *$'\n'* ]] || return 1
  printf '%s' "$val"
}

_proxy_gsettings_set() {
  local schema="$1"
  local key="$2"
  local value="$3"
  local err
  if ! err=$(gsettings set "$schema" "$key" "$value" 2>&1 >/dev/null); then
    err="${err//$'\n'/ }"
    _proxy_log_warn "Command 'gsettings set $schema $key $value' failed${err:+: ${err:0:160}}"
    return 1
  fi
  return 0
}

_proxy_is_owned_gsettings_state() {
  local path="${1:-$PROXY_GSETTINGS_STATE}"
  [[ -f $path && ! -L $path && -r $path ]] || return 1
  local first_line=""
  IFS= read -r first_line <"$path" || return 1
  first_line="${first_line%$'\r'}"
  [[ $first_line == "$PROXY_GSETTINGS_MARKER" ]]
}

_proxy_gsettings_load_state() {
  local -n _prev_ref="$1"
  local -n _applied_ref="$2"
  _proxy_is_owned_gsettings_state "$PROXY_GSETTINGS_STATE" || return 0

  local line cur_id="" cur_prev="" has_prev=0
  while IFS= read -r line || [[ -n $line ]]; do
    line="${line%$'\r'}"
    case "$line" in
      KEY\ *)
        cur_id="${line#KEY }"
        cur_prev=""
        has_prev=0
        ;;
      PREV\ *)
        if [[ -n $cur_id ]]; then
          cur_prev="${line#PREV }"
          has_prev=1
        fi
        ;;
      APPLIED\ *)
        if [[ -n $cur_id && $has_prev -eq 1 ]]; then
          if _proxy_is_managed_gsettings_key "$cur_id"; then
            _prev_ref["$cur_id"]="$cur_prev"
            _applied_ref["$cur_id"]="${line#APPLIED }"
          fi
          cur_id=""
          cur_prev=""
          has_prev=0
        fi
        ;;
    esac
  done <"$PROXY_GSETTINGS_STATE"
}

_proxy_gsettings_save_state() {
  local -n _prev_ref="$1"
  local -n _applied_ref="$2"

  if (( ${#_prev_ref[@]} == 0 )); then
    if _proxy_is_owned_gsettings_state "$PROXY_GSETTINGS_STATE"; then
      rm -f "$PROXY_GSETTINGS_STATE"
    fi
    return 0
  fi

  if [[ -L $PROXY_GSETTINGS_STATE || -e $PROXY_GSETTINGS_STATE ]] && ! _proxy_is_owned_gsettings_state "$PROXY_GSETTINGS_STATE"; then
    _proxy_log_warn "Refusing to overwrite unmanaged GSettings state file $PROXY_GSETTINGS_STATE."
    return 1
  fi

  local dir tmp entry
  dir="$(dirname "$PROXY_GSETTINGS_STATE")"
  if ! mkdir -p "$dir" || ! tmp="$(mktemp "$dir/.gsettings.state.XXXXXX")"; then
    _proxy_log_warn "Failed to prepare GSettings state file $PROXY_GSETTINGS_STATE."
    return 1
  fi

  {
    printf '%s\n' "$PROXY_GSETTINGS_MARKER"
    for entry in "${PROXY_GSETTINGS_KEYS[@]}"; do
      if [[ -n ${_prev_ref[$entry]+x} && -n ${_applied_ref[$entry]+x} ]]; then
        printf 'KEY %s\nPREV %s\nAPPLIED %s\n' "$entry" "${_prev_ref[$entry]}" "${_applied_ref[$entry]}"
      fi
    done
  } >"$tmp"

  if ! mv "$tmp" "$PROXY_GSETTINGS_STATE"; then
    rm -f "$tmp"
    _proxy_log_warn "Failed to write GSettings state file $PROXY_GSETTINGS_STATE."
    return 1
  fi
}

_proxy_gsettings_on() {
  _proxy_has_gsettings || return 0

  if [[ -L $PROXY_GSETTINGS_STATE || -e $PROXY_GSETTINGS_STATE ]] && ! _proxy_is_owned_gsettings_state "$PROXY_GSETTINGS_STATE"; then
    _proxy_log_warn "Refusing to use unmanaged GSettings state file $PROXY_GSETTINGS_STATE; leaving desktop proxy unchanged."
    return 0
  fi
  local gstate_dir
  gstate_dir="$(dirname "$PROXY_GSETTINGS_STATE")"
  if ! mkdir -p "$gstate_dir" || [[ ! -w $gstate_dir ]]; then
    _proxy_log_warn "Failed to prepare writable GSettings state directory; leaving desktop proxy unchanged."
    return 0
  fi

  local g_host="$PROXY_HOST"
  if [[ $g_host == \[*\] ]]; then
    g_host="${g_host:1:${#g_host}-2}"
  fi
  g_host="${g_host//\\/\\\\}"
  g_host="${g_host//\'/\\\'}"

  local ignore_hosts
  ignore_hosts="$(_proxy_format_ignore_hosts "$PROXY_NO_PROXY")"

  local -A old_prev=()
  local -A old_applied=()
  _proxy_gsettings_load_state old_prev old_applied

  local -A new_prev=()
  local -A new_applied=()

  local -A targets=(
    ["org.gnome.system.proxy.http host"]="'$g_host'"
    ["org.gnome.system.proxy.http port"]="$PROXY_PORT"
    ["org.gnome.system.proxy.https host"]="'$g_host'"
    ["org.gnome.system.proxy.https port"]="$PROXY_PORT"
    ["org.gnome.system.proxy.socks host"]="'$g_host'"
    ["org.gnome.system.proxy.socks port"]="$PROXY_PORT"
    ["org.gnome.system.proxy ignore-hosts"]="$ignore_hosts"
    ["org.gnome.system.proxy mode"]="'manual'"
  )

  local entry schema key target current baseline applied
  for entry in "${PROXY_GSETTINGS_KEYS[@]}"; do
    schema="${entry% *}"
    key="${entry#* }"
    target="${targets[$entry]}"

    if ! current="$(_proxy_gsettings_get "$schema" "$key")"; then
      _proxy_log_warn "Failed to read GSettings key '$schema $key'; leaving it unchanged."
      if [[ -n ${old_prev[$entry]+x} && -n ${old_applied[$entry]+x} ]]; then
        new_prev["$entry"]="${old_prev[$entry]}"
        new_applied["$entry"]="${old_applied[$entry]}"
      fi
      continue
    fi

    if [[ -n ${old_prev[$entry]+x} && -n ${old_applied[$entry]+x} && $current == "${old_applied[$entry]}" ]]; then
      baseline="${old_prev[$entry]}"
    else
      baseline="$current"
    fi

    if [[ $current == "$target" ]]; then
      applied="$current"
    else
      if ! _proxy_gsettings_set "$schema" "$key" "$target"; then
        if [[ -n ${old_prev[$entry]+x} && -n ${old_applied[$entry]+x} && $current == "${old_applied[$entry]}" ]]; then
          new_prev["$entry"]="${old_prev[$entry]}"
          new_applied["$entry"]="${old_applied[$entry]}"
        fi
        continue
      fi
      if ! applied="$(_proxy_gsettings_get "$schema" "$key")"; then
        applied="$target"
      fi
    fi

    if [[ $baseline != "$applied" ]]; then
      new_prev["$entry"]="$baseline"
      new_applied["$entry"]="$applied"
    fi
  done

  _proxy_gsettings_save_state new_prev new_applied
}

_proxy_gsettings_off() {
  _proxy_has_gsettings || return 0
  _proxy_is_owned_gsettings_state "$PROXY_GSETTINGS_STATE" || return 0

  local -A prev_map=()
  local -A applied_map=()
  _proxy_gsettings_load_state prev_map applied_map

  local -A rem_prev=()
  local -A rem_applied=()

  local -a order=()
  local mode_key="org.gnome.system.proxy mode"
  local mode_first=0
  if [[ -n ${prev_map[$mode_key]+x} && ${prev_map[$mode_key]} != "'manual'" ]]; then
    mode_first=1
    order+=("$mode_key")
  fi
  local entry
  for entry in "${PROXY_GSETTINGS_KEYS[@]}"; do
    [[ $entry == "$mode_key" ]] && continue
    order+=("$entry")
  done
  if (( mode_first == 0 )); then
    order+=("$mode_key")
  fi

  local schema key current
  for entry in "${order[@]}"; do
    [[ -n ${prev_map[$entry]+x} && -n ${applied_map[$entry]+x} ]] || continue
    schema="${entry% *}"
    key="${entry#* }"

    if ! current="$(_proxy_gsettings_get "$schema" "$key")"; then
      _proxy_log_warn "Failed to read GSettings key '$schema $key'; leaving it unchanged."
      rem_prev["$entry"]="${prev_map[$entry]}"
      rem_applied["$entry"]="${applied_map[$entry]}"
      continue
    fi

    # Preserve edits made after activation.
    if [[ $current != "${applied_map[$entry]}" ]]; then
      continue
    fi

    if ! _proxy_gsettings_set "$schema" "$key" "${prev_map[$entry]}"; then
      rem_prev["$entry"]="${prev_map[$entry]}"
      rem_applied["$entry"]="${applied_map[$entry]}"
    fi
  done

  _proxy_gsettings_save_state rem_prev rem_applied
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

  # Fallback when proxy is already active via our managed environment.d file before env exists.
  if [[ -z $PROXY_HOST && -z $PROXY_PORT && -f $PROXY_STATE ]] && _proxy_is_owned_env_file "$PROXY_ENV_FILE"; then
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

_proxy_is_owned_env_file() {
  local path="${1:-$PROXY_ENV_FILE}"
  [[ -f $path && ! -L $path && -r $path ]] || return 1
  local first_line=""
  IFS= read -r first_line <"$path" || return 1
  first_line="${first_line%$'\r'}"
  [[ $first_line == "$PROXY_ENV_MARKER" ]]
}

_proxy_check_env_file_collision() {
  if [[ -L $PROXY_ENV_FILE || -e $PROXY_ENV_FILE ]] && ! _proxy_is_owned_env_file "$PROXY_ENV_FILE"; then
    _proxy_log_err "Refusing to overwrite unmanaged environment file $PROXY_ENV_FILE."
    return 1
  fi
  return 0
}

_proxy_write_env_file() {
  _proxy_check_env_file_collision || return 1
  local h="http://$PROXY_HOST:$PROXY_PORT"
  local s="socks5://$PROXY_HOST:$PROXY_PORT"
  local dir tmp
  dir="$(dirname "$PROXY_ENV_FILE")"
  if ! mkdir -p "$dir" || ! tmp="$(mktemp "$dir/.90-shicdev-proxy-switch.conf.XXXXXX")"; then
    _proxy_log_err "Failed to prepare environment file $PROXY_ENV_FILE."
    return 1
  fi
  if ! cat >"$tmp" <<EOF || ! mv "$tmp" "$PROXY_ENV_FILE"; then
$PROXY_ENV_MARKER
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

  _proxy_check_env_file_collision || return 1

  local had_state=0
  [[ -f $PROXY_STATE ]] && had_state=1
  if ! mkdir -p "$(dirname "$PROXY_STATE")" || ! touch "$PROXY_STATE"; then
    _proxy_log_err "Failed to create state file $PROXY_STATE."
    return 1
  fi
  if ! _proxy_write_env_file; then
    (( had_state == 0 )) && rm -f "$PROXY_STATE"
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
  local had_plugin_state=0
  [[ -f $PROXY_STATE ]] && had_plugin_state=1
  _proxy_is_owned_env_file "$PROXY_ENV_FILE" && had_plugin_state=1
  _proxy_is_owned_gsettings_state "$PROXY_GSETTINGS_STATE" && had_plugin_state=1

  if [[ -L $PROXY_ENV_FILE || -e $PROXY_ENV_FILE ]]; then
    if _proxy_is_owned_env_file "$PROXY_ENV_FILE"; then
      if ! rm -f "$PROXY_ENV_FILE"; then
        _proxy_log_err "Failed to remove environment file $PROXY_ENV_FILE."
        return 1
      fi
    else
      _proxy_log_warn "Leaving unmanaged environment file $PROXY_ENV_FILE untouched."
    fi
  fi

  if [[ -f $PROXY_STATE || -L $PROXY_STATE ]]; then
    if ! rm -f "$PROXY_STATE"; then
      _proxy_log_err "Failed to remove proxy state file $PROXY_STATE."
      return 1
    fi
  fi

  unset "${PROXY_VARS[@]}"

  if (( had_plugin_state == 1 )); then
    _proxy_run_desktop systemctl --user daemon-reload
    _proxy_run_desktop systemctl --user unset-environment "${PROXY_VARS[@]}"
  fi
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
