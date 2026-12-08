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
mkdir -p "$TMP/bin" "$TMP/config" "$TMP/state" "$TMP/gsettings.db"
printf '#!/usr/bin/env bash\nexit 0\n' >"$TMP/bin/systemctl"
printf '#!/usr/bin/env bash\nexit 0\n' >"$TMP/bin/dbus-update-activation-environment"

cat >"$TMP/bin/gsettings" <<EOF
#!/usr/bin/env bash
db="$TMP/gsettings.db"
log="$TMP/gsettings.log"
case "\${1:-}" in
  list-schemas)
    echo "org.gnome.system.proxy"
    exit 0
    ;;
  get)
    f="\$db/\${2}__\${3}"
    [[ -f \$f ]] || exit 1
    cat "\$f"
    exit 0
    ;;
  set)
    printf '%s\n' "\$4" >"\$db/\${2}__\${3}"
    printf '%s\n' "\$*" >>"\$log"
    exit 0
    ;;
esac
exit 1
EOF
chmod +x "$TMP/bin/systemctl" "$TMP/bin/dbus-update-activation-environment" "$TMP/bin/gsettings"

export PATH="$TMP/bin:$PATH"
export XDG_CONFIG_HOME="$TMP/config"
export XDG_STATE_HOME="$TMP/state"

MANAGED_ENV="$XDG_CONFIG_HOME/environment.d/90-shicdev-proxy-switch.conf"
USER_ENV="$XDG_CONFIG_HOME/environment.d/10-proxy.conf"
GSTATE_FILE="$XDG_STATE_HOME/proxy-switch/gsettings.state"

seed_gsettings() {
  local mode="$1" http_h="$2" http_p="$3" https_h="$4" https_p="$5" socks_h="$6" socks_p="$7" ignore="$8"
  printf '%s\n' "$mode" >"$TMP/gsettings.db/org.gnome.system.proxy__mode"
  printf '%s\n' "$http_h" >"$TMP/gsettings.db/org.gnome.system.proxy.http__host"
  printf '%s\n' "$http_p" >"$TMP/gsettings.db/org.gnome.system.proxy.http__port"
  printf '%s\n' "$https_h" >"$TMP/gsettings.db/org.gnome.system.proxy.https__host"
  printf '%s\n' "$https_p" >"$TMP/gsettings.db/org.gnome.system.proxy.https__port"
  printf '%s\n' "$socks_h" >"$TMP/gsettings.db/org.gnome.system.proxy.socks__host"
  printf '%s\n' "$socks_p" >"$TMP/gsettings.db/org.gnome.system.proxy.socks__port"
  printf '%s\n' "$ignore" >"$TMP/gsettings.db/org.gnome.system.proxy__ignore-hosts"
  : >"$TMP/gsettings.log"
}

assert_gs() {
  local schema="$1" key="$2" expected="$3"
  local actual
  actual="$(gsettings get "$schema" "$key")"
  if [[ $actual != "$expected" ]]; then
    echo "FAIL: gsettings $schema $key expected [$expected], got [$actual]" >&2
    exit 1
  fi
}

seed_gsettings "'none'" "''" "8080" "''" "0" "''" "0" "['localhost', '127.0.0.0/8', '::1']"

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

# Existing user 10-proxy.conf is never overwritten or deleted
mkdir -p "$XDG_CONFIG_HOME/environment.d" "$XDG_CONFIG_HOME/proxy-switch"
printf '# User proxy\nhttp_proxy=http://10.0.0.1:3128\n' >"$USER_ENV"
printf 'PROXY_NO_PROXY=localhost,.corp\n' >"$XDG_CONFIG_HOME/proxy-switch/env"

"$REPO_DIR/proxy.sh" on 127.0.0.1 7890 >/dev/null
[[ "$(printf '%s' "$("$REPO_DIR/proxy.sh" state)")" == $'on\n127.0.0.1:7890' ]]
grep -qx '# Managed by shicdev.proxy-switch' "$MANAGED_ENV"
grep -q '^no_proxy=localhost,.corp$' "$MANAGED_ENV"
grep -q '^http_proxy=http://127.0.0.1:7890$' "$MANAGED_ENV"
[[ "$(cat "$USER_ENV")" == $'# User proxy\nhttp_proxy=http://10.0.0.1:3128' ]]
assert_gs org.gnome.system.proxy.http host "'127.0.0.1'"
assert_gs org.gnome.system.proxy.http port "7890"
assert_gs org.gnome.system.proxy ignore-hosts "['localhost', '*.corp']"
assert_gs org.gnome.system.proxy mode "'manual'"

# Sourcing syncs active proxy env
bash -c '
  source "$1"
  [[ "$http_proxy" == "http://127.0.0.1:7890" ]]
  [[ "$no_proxy" == "localhost,.corp" ]]
' _ "$REPO_DIR/proxy.sh"

# Turning off clears plugin-owned files, keeps user 10-proxy.conf, and restores prior GSettings
"$REPO_DIR/proxy.sh" off >/dev/null
[[ ! -f "$XDG_STATE_HOME/proxy_on" ]]
[[ ! -f "$MANAGED_ENV" ]]
[[ ! -f "$GSTATE_FILE" ]]
[[ "$(cat "$USER_ENV")" == $'# User proxy\nhttp_proxy=http://10.0.0.1:3128' ]]
[[ "$(printf '%s' "$("$REPO_DIR/proxy.sh" state)")" == $'off\n127.0.0.1:7890' ]]
assert_gs org.gnome.system.proxy mode "'none'"
assert_gs org.gnome.system.proxy.http host "''"
assert_gs org.gnome.system.proxy.http port "8080"
assert_gs org.gnome.system.proxy ignore-hosts "['localhost', '127.0.0.0/8', '::1']"

# Collision check: unmanaged file at managed path is refused on enable and preserved on disable
seed_gsettings "'auto'" "'corp.proxy'" "3128" "'corp.proxy'" "3128" "''" "0" "['localhost']"
printf '# Custom unmanaged file\nhttp_proxy=http://corp.proxy:3128\n' >"$MANAGED_ENV"
err_out=""
if err_out="$("$REPO_DIR/proxy.sh" on 127.0.0.1 7890 2>&1 >/dev/null)"; then
  echo "FAIL: proxy.sh on overwrote unmanaged environment.d file" >&2
  exit 1
fi
grep -q '^\[shicdev\.proxy-switch\] ERROR:' <<<"$err_out"
[[ ! -f "$XDG_STATE_HOME/proxy_on" ]]
[[ "$(cat "$MANAGED_ENV")" == $'# Custom unmanaged file\nhttp_proxy=http://corp.proxy:3128' ]]
assert_gs org.gnome.system.proxy mode "'auto'"
assert_gs org.gnome.system.proxy.http host "'corp.proxy'"

warn_out="$("$REPO_DIR/proxy.sh" off 2>&1 >/dev/null)"
grep -q '^\[shicdev\.proxy-switch\] WARN:' <<<"$warn_out"
[[ -f "$MANAGED_ENV" ]]
[[ "$(cat "$MANAGED_ENV")" == $'# Custom unmanaged file\nhttp_proxy=http://corp.proxy:3128' ]]
assert_gs org.gnome.system.proxy mode "'auto'"
assert_gs org.gnome.system.proxy.http host "'corp.proxy'"
rm -f "$MANAGED_ENV"

# Collision check: symlink at managed path is refused even if target has the marker
printf '# Managed by shicdev.proxy-switch\nhttp_proxy=http://victim:1234\n' >"$TMP/external.conf"
ln -s "$TMP/external.conf" "$MANAGED_ENV"
if "$REPO_DIR/proxy.sh" on 127.0.0.1 7890 2>/dev/null; then
  echo "FAIL: proxy.sh on followed symlink at managed environment.d path" >&2
  exit 1
fi
"$REPO_DIR/proxy.sh" off >/dev/null 2>&1
[[ -L "$MANAGED_ENV" ]]
[[ "$(cat "$TMP/external.conf")" == $'# Managed by shicdev.proxy-switch\nhttp_proxy=http://victim:1234' ]]
rm -f "$MANAGED_ENV" "$TMP/external.conf"

# Restores previous 'auto' mode and pre-existing host/port/ignore-hosts
seed_gsettings "'auto'" "'pac-fallback.local'" "3128" "'pac-fallback.local'" "3128" "'socks.local'" "1080" "['localhost', '*.intranet']"
"$REPO_DIR/proxy.sh" on 127.0.0.1 7890 >/dev/null
assert_gs org.gnome.system.proxy mode "'manual'"
assert_gs org.gnome.system.proxy.http host "'127.0.0.1'"
assert_gs org.gnome.system.proxy.socks port "7890"
"$REPO_DIR/proxy.sh" off >/dev/null
assert_gs org.gnome.system.proxy mode "'auto'"
assert_gs org.gnome.system.proxy.http host "'pac-fallback.local'"
assert_gs org.gnome.system.proxy.http port "3128"
assert_gs org.gnome.system.proxy.https host "'pac-fallback.local'"
assert_gs org.gnome.system.proxy.https port "3128"
assert_gs org.gnome.system.proxy.socks host "'socks.local'"
assert_gs org.gnome.system.proxy.socks port "1080"
assert_gs org.gnome.system.proxy ignore-hosts "['localhost', '*.intranet']"

# Restores pre-existing 'manual' proxy without forcing mode to 'none'
seed_gsettings "'manual'" "'corp.proxy'" "3128" "'corp.proxy'" "3128" "''" "0" "['localhost']"
"$REPO_DIR/proxy.sh" on 127.0.0.1 7890 >/dev/null
assert_gs org.gnome.system.proxy mode "'manual'"
assert_gs org.gnome.system.proxy.http host "'127.0.0.1'"
"$REPO_DIR/proxy.sh" off >/dev/null
assert_gs org.gnome.system.proxy mode "'manual'"
assert_gs org.gnome.system.proxy.http host "'corp.proxy'"
assert_gs org.gnome.system.proxy.http port "3128"
assert_gs org.gnome.system.proxy.socks host "''"
assert_gs org.gnome.system.proxy.socks port "0"

# Preserves GSettings edits made after activation while restoring untouched keys
seed_gsettings "'auto'" "'old.proxy'" "3128" "'old.proxy'" "3128" "'old.socks'" "1080" "['localhost']"
"$REPO_DIR/proxy.sh" on 127.0.0.1 7890 >/dev/null
# External user edits after activation
gsettings set org.gnome.system.proxy.http port 9999
gsettings set org.gnome.system.proxy mode "'none'"
gsettings set org.gnome.system.proxy ignore-hosts "['localhost', '*.custom']"
"$REPO_DIR/proxy.sh" off >/dev/null
assert_gs org.gnome.system.proxy.http port "9999"
assert_gs org.gnome.system.proxy mode "'none'"
assert_gs org.gnome.system.proxy ignore-hosts "['localhost', '*.custom']"
assert_gs org.gnome.system.proxy.http host "'old.proxy'"
assert_gs org.gnome.system.proxy.https host "'old.proxy'"
assert_gs org.gnome.system.proxy.https port "3128"
assert_gs org.gnome.system.proxy.socks host "'old.socks'"
assert_gs org.gnome.system.proxy.socks port "1080"

# Re-enabling with a new address preserves original pre-activation baseline
seed_gsettings "'auto'" "'orig.proxy'" "8080" "'orig.proxy'" "8080" "''" "0" "['localhost']"
"$REPO_DIR/proxy.sh" on 127.0.0.1 7890 >/dev/null
"$REPO_DIR/proxy.sh" on 127.0.0.1 7891 >/dev/null
assert_gs org.gnome.system.proxy.http port "7891"
"$REPO_DIR/proxy.sh" off >/dev/null
assert_gs org.gnome.system.proxy mode "'auto'"
assert_gs org.gnome.system.proxy.http host "'orig.proxy'"
assert_gs org.gnome.system.proxy.http port "8080"

# Calling off when inactive does not touch existing GSettings
seed_gsettings "'manual'" "'other.tool'" "1080" "'other.tool'" "1080" "''" "0" "['localhost']"
"$REPO_DIR/proxy.sh" off >/dev/null
assert_gs org.gnome.system.proxy mode "'manual'"
assert_gs org.gnome.system.proxy.http host "'other.tool'"
assert_gs org.gnome.system.proxy.http port "1080"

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

# Unwritable state directory fails cleanly with ERROR log and does not write env file
chmod 500 "$XDG_STATE_HOME"
err_out=""
if err_out="$("$REPO_DIR/proxy.sh" on 127.0.0.1 7890 2>&1 >/dev/null)"; then
  chmod 700 "$XDG_STATE_HOME"
  echo "FAIL: proxy.sh on succeeded with unwritable state dir" >&2
  exit 1
fi
chmod 700 "$XDG_STATE_HOME"
grep -q '^\[shicdev\.proxy-switch\] ERROR:' <<<"$err_out"
[[ ! -e "$MANAGED_ENV" ]]

# edit-config creates missing env file and launches default editor
rm -f "$XDG_CONFIG_HOME/proxy-switch/env"
printf '#!/usr/bin/env bash\nprintf "%%s\n" "$1" > "%s/opened_path"\n' "$TMP" >"$TMP/bin/omarchy-launch-editor"
chmod +x "$TMP/bin/omarchy-launch-editor"
"$REPO_DIR/proxy.sh" edit-config
[[ -f "$XDG_CONFIG_HOME/proxy-switch/env" ]]
[[ "$(cat "$TMP/opened_path")" == "$XDG_CONFIG_HOME/proxy-switch/env" ]]

echo "ALL_TESTS_PASSED"
