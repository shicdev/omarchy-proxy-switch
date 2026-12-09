# Proxy Switch (`shicdev.proxy-switch`)

An Omarchy shell bar plugin for toggling mixed HTTP/SOCKS5 proxy settings across both terminal sessions and systemd/D-Bus GUI apps—pure QML + Python 3 stdlib (plus a thin Bash shell wrapper), with zero third-party dependencies.

## Supported Proxy Types

This plugin is designed for **mixed HTTP + SOCKS5 proxies sharing a single `host:port`** (a single local or LAN endpoint serving both HTTP and SOCKS5).

When enabled, it exports:

| Variables | Value |
| :--- | :--- |
| `http_proxy`, `https_proxy`, `HTTP_PROXY`, `HTTPS_PROXY` | `http://<host>:<port>` |
| `all_proxy`, `ALL_PROXY` | `socks5://<host>:<port>` |
| `no_proxy`, `NO_PROXY` | `PROXY_NO_PROXY` |

**Not currently supported:**
- SOCKS5-only ports (e.g. `ssh -D`)
- Authenticated proxies (`user:pass@host:port`)
- Separate HTTP and SOCKS5 ports

## How It Works

Toggling the proxy synchronizes four layers in one click:

1. **GSettings (`org.gnome.system.proxy`)**: Persists a recovery snapshot before applying `manual` mode (`http` / `https` / `socks` host & port and `ignore-hosts`), and restores only the plugin-changed keys on disable while preserving edits made after activation.
2. **Session environment (`systemctl --user` & D-Bus)**: Persists a recovery snapshot of existing systemd user proxy variables before updating them, and on disable restores only variables that still match what the plugin applied.
3. **Persistent desktop config (`~/.config/environment.d/90-shicdev-proxy-switch.conf`)**: Uses a plugin-owned `environment.d` file with ownership and collision checks so existing user or third-party proxy files are never overwritten or deleted.
4. **Terminal shells (`~/.local/state/proxy-switch/state.json` + optional `~/.bashrc`)**: Keeps interactive terminals in sync while restoring prior shell proxy variables and preserving post-activation shell edits.

## What Takes Effect When

| Scope | Behavior after toggling |
| :--- | :--- |
| **Chrome / Chromium, Firefox (system proxy mode), GTK / GIO apps** | **Immediate** (hot-reloads via `org.gnome.system.proxy`, no restart needed) |
| **Current terminal** (when using `proxy_on` / `proxy_off` / `proxy_toggle`) | **Immediate** |
| **Newly launched GUI apps (`uwsm-app`), Electron apps, newly opened terminals, newly started systemd user services** | **On next launch** (already-running instances must be restarted) |
| **Long-lived session daemons started at login** | **Restart the service or re-login** |
| **Already-open other terminals** | **Not updated automatically** (run `proxy_on` / `proxy_off` or open a new terminal) |
| **Apps ignoring `http_proxy` / `all_proxy` / GSettings, or non-TCP traffic** | **Not affected** (requires a network-layer TUN proxy) |

---

## Installation (Omarchy Plugin Store / CLI)

Install and enable directly from Git:

```bash
omarchy plugin add https://github.com/shicdev/omarchy-proxy-switch.git --enable
```

Update or remove using Omarchy's built-in plugin commands:

```bash
omarchy plugin update shicdev.proxy-switch
omarchy plugin remove shicdev.proxy-switch
```

### Optional: Terminal Shell Integration

The bar plugin works out of the box for systemd user services, D-Bus activation, and GUI apps (`~/.config/environment.d/90-shicdev-proxy-switch.conf`).

To also sync interactive Bash terminals automatically and get `proxy_on` / `proxy_off` / `proxy_toggle` / `proxy_status` commands, add one line to `~/.bashrc`:

```bash
[[ -f ~/.config/omarchy/plugins/shicdev.proxy-switch/proxy.sh ]] && source ~/.config/omarchy/plugins/shicdev.proxy-switch/proxy.sh
```

---

## Configuration

Your proxy address entered in the bar panel is saved automatically to `~/.config/proxy-switch/env`. Click the **`env`** button in the panel to open it directly in your system default editor (`omarchy-launch-editor`, e.g., to customize `PROXY_NO_PROXY`):

```bash
PROXY_HOST=127.0.0.1
PROXY_PORT=7890
PROXY_NO_PROXY=localhost,127.0.0.1,::1,192.168.0.0/16,10.0.0.0/8,172.16.0.0/12,.local
```

Runtime files managed automatically when toggling:
- `~/.local/state/proxy-switch/state.json` — unified recovery snapshot (`active`, `environment.d` content, GSettings, and systemd user environment) persisted before mutating live settings
- `~/.config/environment.d/90-shicdev-proxy-switch.conf` — plugin-owned persistent systemd/GUI environment file

---

## Logging

Follow plugin logs in the running Omarchy shell:

```bash
qs log -p "${OMARCHY_PATH:-/usr/share/omarchy}/shell" -f | grep shicdev.proxy-switch
```

Run the backend directly in a terminal to inspect status or reproduce an error:

```bash
python3 ~/.config/omarchy/plugins/shicdev.proxy-switch/proxy.py status
python3 ~/.config/omarchy/plugins/shicdev.proxy-switch/proxy.py ip
```

---

## SSH Remote Sessions

`~/.config/environment.d/90-shicdev-proxy-switch.conf` and `systemctl --user` only apply to desktop sessions and systemd user services. Non-interactive SSH sessions (such as VS Code / Antigravity Remote SSH servers) do not load `environment.d` automatically.

For SSH Remote IDEs, either:
- Set `http.proxy` in the **Remote** settings (e.g., `http://127.0.0.1:7890`) and reload the window, or
- Enable `PermitUserEnvironment yes` in `/etc/ssh/sshd_config` (and restart `sshd`) if you manage `~/.ssh/environment` separately.

## Repository Structure

```text
proxy-switch/
├── LICENSE           # MIT license
├── manifest.json     # Omarchy plugin manifest (repo root for `omarchy plugin add`)
├── Panel.qml         # Bar widget & KeyboardPanel UI
├── proxy.py          # Self-contained Python 3 stdlib backend
├── proxy.sh          # Thin Bash CLI & optional ~/.bashrc shell wrapper
├── pyproject.toml    # Dev-only ruff & ty lint/typecheck configuration (zero runtime deps)
├── i18n/
│   ├── en.json       # English strings (fallback)
│   ├── fa.json       # Persian strings
│   ├── ko.json       # Korean strings
│   ├── ru.json       # Russian strings
│   └── zh-CN.json    # Simplified Chinese strings
└── tests/
    ├── test_proxy.py # Python unittest suite for proxy.py
    └── test.sh       # Manifest, i18n, Python unittest, and shell wrapper tests
```

## Development & Verification

```bash
./tests/test.sh
uvx ruff check .
uvx ty check .
omarchy plugin validate .
omarchy agent look plugin .
```
