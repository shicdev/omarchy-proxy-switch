#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "==> 1. Python syntax, Bash syntax & Omarchy manifest validation..."
PYTHONDONTWRITEBYTECODE=1 python3 -B -c '
import ast, pathlib, sys
for p in sys.argv[1:]:
    ast.parse(pathlib.Path(p).read_text(encoding="utf-8"), filename=p)
' "$REPO_DIR/proxy.py" "$REPO_DIR/tests/test_proxy.py"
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

echo "==> 3. Running Python unittest suite for proxy.py..."
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s "$REPO_DIR/tests" -p 'test_*.py' -v

echo "==> 4. Running thin proxy.sh interactive shell & CLI wrapper tests..."
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/bin" "$TMP/config" "$TMP/state" "$TMP/gsettings.db" "$TMP/systemd.db"

cat >"$TMP/bin/systemctl" <<EOF
#!/usr/bin/env bash
[[ \${1:-} == "--user" ]] && shift
case "\${1:-}" in
  daemon-reload) exit 0 ;;
  show-environment)
    for f in "$TMP/systemd.db"/*; do
      [[ -f \$f ]] || continue
      printf '%s=%s\n' "\$(basename "\$f")" "\$(cat "\$f")"
    done
    exit 0 ;;
  set-environment)
    shift
    for kv in "\$@"; do printf '%s' "\${kv#*=}" >"$TMP/systemd.db/\${kv%%=*}"; done
    exit 0 ;;
  unset-environment)
    shift
    for k in "\$@"; do rm -f "$TMP/systemd.db/\$k"; done
    exit 0 ;;
esac
exit 1
EOF
printf '#!/usr/bin/env bash\nexit 0\n' >"$TMP/bin/dbus-update-activation-environment"
cat >"$TMP/bin/gsettings" <<EOF
#!/usr/bin/env bash
case "\${1:-}" in
  list-schemas) echo "org.gnome.system.proxy"; exit 0 ;;
  get) cat "$TMP/gsettings.db/\${2}__\${3}"; exit 0 ;;
  set) printf '%s\n' "\$4" >"$TMP/gsettings.db/\${2}__\${3}"; exit 0 ;;
esac
exit 1
EOF
chmod +x "$TMP/bin/"*

for f in org.gnome.system.proxy__mode org.gnome.system.proxy.http__host org.gnome.system.proxy.https__host org.gnome.system.proxy.socks__host; do
  printf '%s\n' "'none'" >"$TMP/gsettings.db/$f"
done
for f in org.gnome.system.proxy.http__port org.gnome.system.proxy.https__port org.gnome.system.proxy.socks__port; do
  printf '%s\n' "0" >"$TMP/gsettings.db/$f"
done
printf '%s\n' "['localhost']" >"$TMP/gsettings.db/org.gnome.system.proxy__ignore-hosts"

export PATH="$TMP/bin:$PATH"
export XDG_CONFIG_HOME="$TMP/config"
export XDG_STATE_HOME="$TMP/state"
unset http_proxy https_proxy all_proxy no_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY

# Direct CLI forwarding via proxy.sh
"$REPO_DIR/proxy.sh" on 127.0.0.1 7890 >/dev/null
[[ "$(printf '%s' "$("$REPO_DIR/proxy.sh" state)")" == $'on\n127.0.0.1:7890' ]]
"$REPO_DIR/proxy.sh" off >/dev/null
[[ "$(printf '%s' "$("$REPO_DIR/proxy.sh" state)")" == $'off\n127.0.0.1:7890' ]]

# Interactive shell integration under strict bash -eu:
# - preserves pre-existing shell vars when inactive
# - restores prior shell vars on proxy_off
# - preserves post-activation shell edits
bash -eu -c '
  export http_proxy="http://preexisting-shell:3128"
  export no_proxy="localhost,.shell"
  source "$1"
  [[ "$http_proxy" == "http://preexisting-shell:3128" ]]
  [[ "$no_proxy" == "localhost,.shell" ]]
  proxy_on 127.0.0.1 7890 >/dev/null
  [[ "$http_proxy" == "http://127.0.0.1:7890" ]]
  [[ "$https_proxy" == "http://127.0.0.1:7890" ]]
  export no_proxy="localhost,.edited-in-shell"
  proxy_off >/dev/null
  [[ "$http_proxy" == "http://preexisting-shell:3128" ]]
  [[ "$no_proxy" == "localhost,.edited-in-shell" ]]
  [[ -z "${https_proxy+x}" ]]
' _ "$REPO_DIR/proxy.sh"

echo "ALL_TESTS_PASSED"
