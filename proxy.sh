#!/usr/bin/env bash
# proxy.sh — Thin Bash CLI & interactive shell wrapper for proxy.py
# Optional terminal use: source ~/.config/omarchy/plugins/shicdev.proxy-switch/proxy.sh
# Direct CLI use:        proxy.sh {on [host port]|off|toggle|status|state|address|set-address <host> <port>|clear-address|edit-config [host port]|ip}

_PROXY_SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
_PROXY_PY="$_PROXY_SCRIPT_DIR/proxy.py"
PROXY_VARS=(http_proxy https_proxy all_proxy no_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY)

# Preserve per-shell snapshot across repeated `source proxy.sh` calls in interactive shells.
declare -p _PROXY_SHELL_PREV_SET >/dev/null 2>&1 || declare -A _PROXY_SHELL_PREV_SET=()
declare -p _PROXY_SHELL_PREV_VAL >/dev/null 2>&1 || declare -A _PROXY_SHELL_PREV_VAL=()
declare -p _PROXY_SHELL_APPLIED >/dev/null 2>&1 || declare -A _PROXY_SHELL_APPLIED=()

_proxy_restore_shell_env() {
  local var
  for var in "${PROXY_VARS[@]}"; do
    [[ -n ${_PROXY_SHELL_APPLIED[$var]+x} ]] || continue
    # Preserve edits or removals made in the shell after activation.
    if [[ -n ${!var+x} && ${!var} == "${_PROXY_SHELL_APPLIED[$var]}" ]]; then
      if [[ ${_PROXY_SHELL_PREV_SET[$var]:-0} -eq 1 ]]; then
        export "$var=${_PROXY_SHELL_PREV_VAL[$var]:-}"
      else
        unset "$var"
      fi
    fi
    unset "_PROXY_SHELL_APPLIED[$var]" "_PROXY_SHELL_PREV_SET[$var]" "_PROXY_SHELL_PREV_VAL[$var]"
  done
}

_proxy_is_allowed_var() {
  local candidate="$1"
  local var
  for var in "${PROXY_VARS[@]}"; do
    [[ $var == "$candidate" ]] && return 0
  done
  return 1
}

_proxy_sync_env() {
  local output status line key val cur_set cur_val
  output="$(python3 "$_PROXY_PY" shell-env 2>/dev/null)" || return 0
  IFS= read -r status <<<"$output"
  if [[ $status != "on" ]]; then
    _proxy_restore_shell_env
    return 0
  fi

  local first=1
  while IFS= read -r line; do
    if (( first == 1 )); then
      first=0
      continue
    fi
    [[ $line == *=* ]] || continue
    key="${line%%=*}"
    _proxy_is_allowed_var "$key" || continue
    val="${line#*=}"
    if [[ -n ${!key+x} ]]; then
      cur_set=1
      cur_val="${!key}"
    else
      cur_set=0
      cur_val=""
    fi
    if [[ -n ${_PROXY_SHELL_APPLIED[$key]+x} && $cur_set -eq 1 && $cur_val == "${_PROXY_SHELL_APPLIED[$key]}" ]]; then
      : # Keep original pre-activation shell baseline.
    else
      _PROXY_SHELL_PREV_SET["$key"]="$cur_set"
      _PROXY_SHELL_PREV_VAL["$key"]="$cur_val"
    fi
    export "$key=$val"
    _PROXY_SHELL_APPLIED["$key"]="$val"
  done <<<"$output"
}

proxy_on() {
  local rc=0
  python3 "$_PROXY_PY" on "$@" || rc=$?
  _proxy_sync_env
  return "$rc"
}

proxy_off() {
  local rc=0
  python3 "$_PROXY_PY" off || rc=$?
  (( rc == 0 )) && _proxy_restore_shell_env
  return "$rc"
}

proxy_toggle() {
  local rc=0
  python3 "$_PROXY_PY" toggle "$@" || rc=$?
  _proxy_sync_env
  return "$rc"
}

proxy_status() { python3 "$_PROXY_PY" status; }
proxy_state() { python3 "$_PROXY_PY" state; }
proxy_address() { python3 "$_PROXY_PY" address; }
proxy_set_address() { python3 "$_PROXY_PY" set-address "$@"; }
proxy_clear_address() { python3 "$_PROXY_PY" clear-address; }
proxy_edit_config() { python3 "$_PROXY_PY" edit-config "$@"; }
proxy_ip() { python3 "$_PROXY_PY" ip; }

if [[ "${BASH_SOURCE[0]:-}" == "$0" ]]; then
  exec python3 "$_PROXY_PY" "$@"
else
  _proxy_sync_env
fi
