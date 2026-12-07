#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "==> 1. Bash syntax & Omarchy manifest validation..."
bash -n "$REPO_DIR/proxy.sh"
if command -v omarchy >/dev/null 2>&1; then
  omarchy plugin validate "$REPO_DIR"
fi

echo "==> 2. Checking i18n JSON catalogs..."
jq -e 'type == "object" and (length > 0)' "$REPO_DIR/i18n/en.json" >/dev/null
for catalog in "$REPO_DIR"/i18n/*.json; do
  jq -e 'type == "object" and (length > 0)' "$catalog" >/dev/null
  diff -u \
    <(jq -r 'keys[]' "$REPO_DIR/i18n/en.json" | sort) \
    <(jq -r 'keys[]' "$catalog" | sort)
done

echo "==> 3. Running proxy.sh isolated functional & safety tests..."
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/bin" "$TMP/config" "$TMP/state"
printf '#!/usr/bin/env bash\nexit 0\n' >"$TMP/bin/systemctl"
printf '#!/usr/bin/env bash\nexit 0\n' >"$TMP/bin/dbus-update-activation-environment"
cat >"$TMP/bin/gsettings" <<EOF
#!/usr/bin/env bash
if [[ \${1:-} == "list-schemas" ]]; then
  echo "org.gnome.system.proxy"
  exit 0
fi
printf '%s\n' "\$*" >> "$TMP/gsettings.log"
EOF
chmod +x "$TMP/bin/systemctl" "$TMP/bin/dbus-update-activation-environment" "$TMP/bin/gsettings"

export PATH="$TMP/bin:$PATH"
export XDG_CONFIG_HOME="$TMP/config"
export XDG_STATE_HOME="$TMP/state"

# Refuses enabling when address is empty
if "$REPO_DIR/proxy.sh" on 2>/dev/null; then
  echo "FAIL: proxy.sh on succeeded with empty address" >&2
  exit 1
fi

# Refuses invalid / injection / markup-shaped host or port
for bad_host in '127.0.0.1;id' '$(whoami)' '<img src=x>' '-badhost'; do
  if "$REPO_DIR/proxy.sh" on "$bad_host" 7890 2>/dev/null; then
    echo "FAIL: proxy.sh accepted bad host: $bad_host" >&2
    exit 1
  fi
done
if "$REPO_DIR/proxy.sh" set-address 127.0.0.1 99999 2>/dev/null; then
  echo "FAIL: proxy.sh accepted out-of-range port" >&2
  exit 1
fi

# Preserves custom PROXY_NO_PROXY across on / off / clear-address
mkdir -p "$XDG_CONFIG_HOME/proxy-switch"
printf 'PROXY_NO_PROXY=localhost,.corp\n' >"$XDG_CONFIG_HOME/proxy-switch/env"

"$REPO_DIR/proxy.sh" on 127.0.0.1 7890 >/dev/null
[[ "$(printf '%s' "$("$REPO_DIR/proxy.sh" state)")" == $'on\n127.0.0.1:7890' ]]
grep -q '^no_proxy=localhost,.corp$' "$XDG_CONFIG_HOME/environment.d/10-proxy.conf"
grep -q '^http_proxy=http://127.0.0.1:7890$' "$XDG_CONFIG_HOME/environment.d/10-proxy.conf"
grep -q "set org.gnome.system.proxy.http host '127.0.0.1'" "$TMP/gsettings.log"
grep -q "set org.gnome.system.proxy.http port 7890" "$TMP/gsettings.log"
grep -q "set org.gnome.system.proxy ignore-hosts \['localhost', '\*\.corp'\]" "$TMP/gsettings.log"
grep -q "set org.gnome.system.proxy mode 'manual'" "$TMP/gsettings.log"

# Sourcing syncs active proxy env
bash -c '
  source "$1"
  [[ "$http_proxy" == "http://127.0.0.1:7890" ]]
  [[ "$no_proxy" == "localhost,.corp" ]]
' _ "$REPO_DIR/proxy.sh"

# Turning off clears state & environment.d file, keeps saved address
"$REPO_DIR/proxy.sh" off >/dev/null
[[ ! -f "$XDG_STATE_HOME/proxy_on" ]]
[[ ! -f "$XDG_CONFIG_HOME/environment.d/10-proxy.conf" ]]
[[ "$(printf '%s' "$("$REPO_DIR/proxy.sh" state)")" == $'off\n127.0.0.1:7890' ]]
grep -q "set org.gnome.system.proxy mode 'none'" "$TMP/gsettings.log"

# Clearing address prevents re-enabling
"$REPO_DIR/proxy.sh" clear-address
[[ -z "$("$REPO_DIR/proxy.sh" address)" ]]
if "$REPO_DIR/proxy.sh" on 2>/dev/null; then
  echo "FAIL: proxy.sh on succeeded after clear-address" >&2
  exit 1
fi

# Desktop sync failure logs WARN without aborting toggle
printf '#!/usr/bin/env bash\necho "bus unavailable" >&2\nexit 1\n' >"$TMP/bin/systemctl"
warn_out="$("$REPO_DIR/proxy.sh" on 127.0.0.1 7890 2>&1 >/dev/null)"
grep -q '^\[shicdev\.proxy-switch\] WARN:' <<<"$warn_out"
"$REPO_DIR/proxy.sh" off >/dev/null 2>&1

# Unwritable state directory fails cleanly with ERROR log
chmod 500 "$XDG_STATE_HOME"
err_out=""
if err_out="$("$REPO_DIR/proxy.sh" on 127.0.0.1 7890 2>&1 >/dev/null)"; then
  chmod 700 "$XDG_STATE_HOME"
  echo "FAIL: proxy.sh on succeeded with unwritable state dir" >&2
  exit 1
fi
chmod 700 "$XDG_STATE_HOME"
grep -q '^\[shicdev\.proxy-switch\] ERROR:' <<<"$err_out"

# edit-config creates missing env file and launches default editor
rm -f "$XDG_CONFIG_HOME/proxy-switch/env"
printf '#!/usr/bin/env bash\nprintf "%%s\n" "$1" > "%s/opened_path"\n' "$TMP" >"$TMP/bin/omarchy-launch-editor"
chmod +x "$TMP/bin/omarchy-launch-editor"
"$REPO_DIR/proxy.sh" edit-config
[[ -f "$XDG_CONFIG_HOME/proxy-switch/env" ]]
[[ "$(cat "$TMP/opened_path")" == "$XDG_CONFIG_HOME/proxy-switch/env" ]]

echo "ALL_TESTS_PASSED"
