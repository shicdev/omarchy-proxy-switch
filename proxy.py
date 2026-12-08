#!/usr/bin/env python3
"""Self-contained proxy switch backend for Omarchy bar & terminal."""

from __future__ import annotations

import errno
import ipaddress
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LOG_PREFIX = "[shicdev.proxy-switch]"
STATE_MANAGED_BY = "shicdev.proxy-switch"
STATE_VERSION = 1
ENV_MARKER = "# Managed by shicdev.proxy-switch"
DEFAULT_NO_PROXY = "localhost,127.0.0.1,::1,192.168.0.0/16,10.0.0.0/8,172.16.0.0/12,.local"

PROXY_VARS: tuple[str, ...] = (
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
)

GSETTINGS_KEYS: tuple[tuple[str, str], ...] = (
    ("org.gnome.system.proxy.http", "host"),
    ("org.gnome.system.proxy.http", "port"),
    ("org.gnome.system.proxy.https", "host"),
    ("org.gnome.system.proxy.https", "port"),
    ("org.gnome.system.proxy.socks", "host"),
    ("org.gnome.system.proxy.socks", "port"),
    ("org.gnome.system.proxy", "ignore-hosts"),
    ("org.gnome.system.proxy", "mode"),
)
GSETTINGS_KEY_IDS: frozenset[str] = frozenset(f"{s} {k}" for s, k in GSETTINGS_KEYS)
GSETTINGS_MODE_ID = "org.gnome.system.proxy mode"

_LABEL_RE = re.compile(r"\A[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?\Z")
_ALL_DIGITS_DOTS_RE = re.compile(r"\A[0-9.]+\Z")
_PORT_RE = re.compile(r"\A[1-9][0-9]{0,4}\Z")
_NO_PROXY_ITEM_RE = re.compile(r"\A[A-Za-z0-9.*:/_-]+\Z")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


class UnmanagedPathError(OSError):
    """Raised when a target path is a symlink, non-regular file, or not owned by this plugin."""


@dataclass(frozen=True)
class Paths:
    config_file: Path
    state_file: Path
    env_file: Path


@dataclass
class Config:
    host: str = ""
    port: str = ""
    no_proxy: str = DEFAULT_NO_PROXY


def _xdg_dir(env_var: str, fallback: Path) -> Path:
    raw = os.environ.get(env_var, "")
    if raw and "\x00" not in raw:
        candidate = Path(raw)
        if candidate.is_absolute():
            return candidate
    return fallback


def get_paths() -> Paths:
    home = Path.home()
    config_home = _xdg_dir("XDG_CONFIG_HOME", home / ".config")
    state_home = _xdg_dir("XDG_STATE_HOME", home / ".local" / "state")
    return Paths(
        config_file=config_home / "proxy-switch" / "env",
        state_file=state_home / "proxy-switch" / "state.json",
        env_file=config_home / "environment.d" / "90-shicdev-proxy-switch.conf",
    )


def log_warn(msg: str) -> None:
    print(f"{LOG_PREFIX} WARN: {msg}", file=sys.stderr)


def log_err(msg: str) -> None:
    print(f"{LOG_PREFIX} ERROR: {msg}", file=sys.stderr)


def sanitize_terminal_text(val: object, max_len: int = 80) -> str:
    text = str(val or "")
    text = _ANSI_CSI_RE.sub("", text)
    text = _CTRL_RE.sub(" ", text)
    text = " ".join(text.split())
    return text[:max_len]


def is_valid_host(host: str) -> bool:
    if not host or "\n" in host or "\r" in host:
        return False
    if host.startswith("[") and host.endswith("]"):
        inner = host[1:-1]
        if not inner or "%" in inner or len(inner) > 45:
            return False
        try:
            ipaddress.IPv6Address(inner)
        except ValueError:
            return False
        return True
    if len(host) > 253 or host.startswith(("-", ".")) or host.endswith(".") or ".." in host:
        return False
    if _ALL_DIGITS_DOTS_RE.fullmatch(host):
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return False
        return True
    return all(_LABEL_RE.fullmatch(label) for label in host.split("."))


def is_valid_port(port: str) -> bool:
    if "\n" in port or "\r" in port or not _PORT_RE.fullmatch(port):
        return False
    return 1 <= int(port) <= 65535


def normalize_no_proxy(val: str) -> str | None:
    if "\n" in val or "\r" in val or len(val) > 2048:
        return None
    items: list[str] = []
    for part in val.split(","):
        item = part.strip()
        if not item:
            continue
        if len(item) > 255 or item.startswith("-") or not _NO_PROXY_ITEM_RE.fullmatch(item):
            return None
        if "/" in item:
            try:
                ipaddress.ip_network(item, strict=False)
            except ValueError:
                return None
        items.append(item)
    return ",".join(items)


def is_valid_no_proxy(val: str) -> bool:
    return normalize_no_proxy(val) is not None


def has_valid_address(cfg: Config) -> bool:
    return is_valid_host(cfg.host) and is_valid_port(cfg.port)


def read_regular_text(path: Path) -> str | None:
    """Read UTF-8 text from a regular, non-symlink file using O_NOFOLLOW."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR):
            raise UnmanagedPathError(f"Non-regular or symlink path: {path}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnmanagedPathError(f"Non-regular path: {path}")
        with os.fdopen(fd, "r", encoding="utf-8", errors="strict") as handle:
            fd = -1
            return handle.read()
    except UnicodeDecodeError as exc:
        raise UnmanagedPathError(f"Non-UTF-8 file: {path}") from exc
    finally:
        if fd != -1:
            os.close(fd)


def assert_not_symlink_or_nonregular(path: Path) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise UnmanagedPathError(f"Refusing to touch non-regular or symlink path: {path}")


def atomic_write_regular(
    path: Path,
    content: str,
    *,
    allow_existing: Callable[[str], bool] | None = None,
) -> None:
    """Atomically write a regular file after symlink and optional ownership checks."""
    assert_not_symlink_or_nonregular(path)
    existing = read_regular_text(path)
    if existing is not None and allow_existing is not None and not allow_existing(existing):
        raise UnmanagedPathError(f"Refusing to overwrite unmanaged or modified file: {path}")

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def run_cmd(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        args,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def format_cmd_err(args: list[str], proc: subprocess.CompletedProcess[str]) -> str:
    err = (proc.stderr or proc.stdout or "").replace("\n", " ").strip()
    suffix = f": {err[:160]}" if err else ""
    return f"Command '{' '.join(args)}' failed{suffix}"


def empty_state() -> dict[str, Any]:
    return {
        "managed_by": STATE_MANAGED_BY,
        "version": STATE_VERSION,
        "active": False,
        "env_file": None,
        "gsettings": {},
        "systemd": {},
    }


def is_owned_state_text(raw: str) -> bool:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return False
    return (
        isinstance(data, dict)
        and data.get("managed_by") == STATE_MANAGED_BY
        and data.get("version") == STATE_VERSION
    )


def env_entry_matches(entry: dict[str, Any] | None, content: str) -> bool:
    if not isinstance(entry, dict):
        return False
    applied = entry.get("applied_content")
    pending = entry.get("pending_content")
    return (isinstance(applied, str) and content == applied) or (
        isinstance(pending, str) and content == pending
    )


def value_entry_matches(entry: dict[str, Any] | None, current: str) -> bool:
    if not isinstance(entry, dict):
        return False
    applied = entry.get("applied")
    pending = entry.get("pending")
    return (isinstance(applied, str) and current == applied) or (
        isinstance(pending, str) and current == pending
    )


def load_state(paths: Paths) -> dict[str, Any] | None:
    """Load and validate the plugin state file. Returns None if absent."""
    raw = read_regular_text(paths.state_file)
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise UnmanagedPathError(f"Invalid or unmanaged state file: {paths.state_file}") from exc
    if (
        not isinstance(data, dict)
        or data.get("managed_by") != STATE_MANAGED_BY
        or data.get("version") != STATE_VERSION
    ):
        raise UnmanagedPathError(f"Unmanaged state file: {paths.state_file}")

    state = empty_state()
    state["active"] = bool(data.get("active", False))

    env_file = data.get("env_file")
    if isinstance(env_file, dict):
        clean_env: dict[str, str] = {}
        if isinstance(env_file.get("applied_content"), str):
            clean_env["applied_content"] = env_file["applied_content"]
        if isinstance(env_file.get("pending_content"), str):
            clean_env["pending_content"] = env_file["pending_content"]
        if clean_env:
            state["env_file"] = clean_env

    raw_gs = data.get("gsettings")
    if isinstance(raw_gs, dict):
        gs_clean: dict[str, dict[str, str]] = {}
        for key_id, entry in raw_gs.items():
            if (
                key_id in GSETTINGS_KEY_IDS
                and isinstance(entry, dict)
                and isinstance(entry.get("prev"), str)
                and isinstance(entry.get("applied"), str)
            ):
                clean_gs_entry: dict[str, str] = {
                    "prev": entry["prev"],
                    "applied": entry["applied"],
                }
                if isinstance(entry.get("pending"), str):
                    clean_gs_entry["pending"] = entry["pending"]
                gs_clean[key_id] = clean_gs_entry
        state["gsettings"] = gs_clean

    raw_sd = data.get("systemd")
    if isinstance(raw_sd, dict):
        sd_clean: dict[str, dict[str, Any]] = {}
        for var, entry in raw_sd.items():
            if (
                var in PROXY_VARS
                and isinstance(entry, dict)
                and isinstance(entry.get("prev_set"), bool)
                and isinstance(entry.get("prev"), str)
                and isinstance(entry.get("applied"), str)
            ):
                clean_sd_entry: dict[str, Any] = {
                    "prev_set": entry["prev_set"],
                    "prev": entry["prev"],
                    "applied": entry["applied"],
                }
                if isinstance(entry.get("pending"), str):
                    clean_sd_entry["pending"] = entry["pending"]
                sd_clean[var] = clean_sd_entry
        state["systemd"] = sd_clean

    return state


def save_state(paths: Paths, state: dict[str, Any]) -> None:
    payload = json.dumps(state, indent=2, sort_keys=True) + "\n"
    atomic_write_regular(paths.state_file, payload, allow_existing=is_owned_state_text)


def remove_state_file(paths: Paths) -> None:
    raw = read_regular_text(paths.state_file)
    if raw is None:
        return
    if not is_owned_state_text(raw):
        raise UnmanagedPathError(f"Refusing to remove unmanaged state file: {paths.state_file}")
    paths.state_file.unlink()


def load_config(paths: Paths, *, strict: bool = False) -> Config:
    cfg = Config()
    try:
        raw = read_regular_text(paths.config_file)
    except OSError:
        if strict:
            raise
        raw = None

    if raw is not None:
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, val = stripped.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if key == "PROXY_HOST":
                cfg.host = val
            elif key == "PROXY_PORT":
                cfg.port = val
            elif key == "PROXY_NO_PROXY" and val:
                cfg.no_proxy = val

    return cfg


def save_config(paths: Paths, cfg: Config) -> None:
    content = (
        "# Proxy Switch configuration\n"
        f"PROXY_HOST={cfg.host}\n"
        f"PROXY_PORT={cfg.port}\n"
        f"PROXY_NO_PROXY={cfg.no_proxy}\n"
    )
    atomic_write_regular(paths.config_file, content)


def build_proxy_env_map(cfg: Config) -> dict[str, str]:
    http_url = f"http://{cfg.host}:{cfg.port}"
    socks_url = f"socks5://{cfg.host}:{cfg.port}"
    return {
        "http_proxy": http_url,
        "https_proxy": http_url,
        "all_proxy": socks_url,
        "no_proxy": cfg.no_proxy,
        "HTTP_PROXY": http_url,
        "HTTPS_PROXY": http_url,
        "ALL_PROXY": socks_url,
        "NO_PROXY": cfg.no_proxy,
    }


def render_env_file(cfg: Config) -> str:
    env_map = build_proxy_env_map(cfg)
    lines = [
        ENV_MARKER,
        "# Persistent proxy environment for terminal, user services, and GUI launches.",
        *(f"{var}={env_map[var]}" for var in PROXY_VARS),
    ]
    return "\n".join(lines) + "\n"


def format_ignore_hosts(raw: str) -> str:
    items: list[str] = []
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        if item.startswith("."):
            item = f"*{item}"
        escaped = item.replace("\\", "\\\\").replace("'", "\\'")
        items.append(f"'{escaped}'")
    if not items:
        return "@as []"
    return "[" + ", ".join(items) + "]"


def has_gsettings() -> bool:
    if shutil.which("gsettings") is None:
        return False
    proc = run_cmd(["gsettings", "list-schemas"])
    return proc.returncode == 0 and "org.gnome.system.proxy" in proc.stdout.splitlines()


def gsettings_get(schema: str, key: str) -> str | None:
    proc = run_cmd(["gsettings", "get", schema, key])
    if proc.returncode != 0:
        return None
    val = proc.stdout.rstrip("\r\n")
    if not val or "\n" in val:
        return None
    return val


def gsettings_set(schema: str, key: str, value: str) -> bool:
    args = ["gsettings", "set", schema, key, value]
    proc = run_cmd(args)
    if proc.returncode != 0:
        log_err(format_cmd_err(args, proc))
        return False
    return True


def build_gsettings_targets(cfg: Config) -> dict[str, str]:
    g_host = cfg.host[1:-1] if cfg.host.startswith("[") and cfg.host.endswith("]") else cfg.host
    g_host = g_host.replace("\\", "\\\\").replace("'", "\\'")
    ignore_hosts = format_ignore_hosts(cfg.no_proxy)
    return {
        "org.gnome.system.proxy.http host": f"'{g_host}'",
        "org.gnome.system.proxy.http port": cfg.port,
        "org.gnome.system.proxy.https host": f"'{g_host}'",
        "org.gnome.system.proxy.https port": cfg.port,
        "org.gnome.system.proxy.socks host": f"'{g_host}'",
        "org.gnome.system.proxy.socks port": cfg.port,
        "org.gnome.system.proxy ignore-hosts": ignore_hosts,
        "org.gnome.system.proxy mode": "'manual'",
    }


def read_systemd_env() -> dict[str, str] | None:
    args = ["systemctl", "--user", "show-environment"]
    proc = run_cmd(args)
    if proc.returncode != 0:
        log_err(format_cmd_err(args, proc))
        return None
    result: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        if key in PROXY_VARS:
            result[key] = val
    return result


def plan_gsettings_on(
    cfg: Config,
    old_gs: dict[str, dict[str, str]],
) -> (
    tuple[
        dict[str, str],
        dict[str, str],
        dict[str, str],
        dict[str, dict[str, str]],
        list[tuple[str, str]],
    ]
    | None
):
    """Read live GSettings and compute recovery plan without modifying live state."""
    targets = build_gsettings_targets(cfg)
    current_map: dict[str, str] = {}
    baseline_map: dict[str, str] = {}
    pre_gs: dict[str, dict[str, str]] = {}
    to_set: list[tuple[str, str]] = []

    for schema, key in GSETTINGS_KEYS:
        key_id = f"{schema} {key}"
        target = targets[key_id]
        current = gsettings_get(schema, key)
        if current is None:
            log_err(f"Failed to read GSettings key '{key_id}'.")
            return None
        current_map[key_id] = current

        old_entry = old_gs.get(key_id)
        is_owned = value_entry_matches(old_entry, current)
        baseline = old_entry["prev"] if old_entry is not None and is_owned else current
        baseline_map[key_id] = baseline

        if current != target:
            to_set.append((schema, key))

        if is_owned and current != target:
            pre_gs[key_id] = {"prev": baseline, "applied": current, "pending": target}
        elif baseline != target:
            pre_gs[key_id] = {"prev": baseline, "applied": target}
        elif is_owned:
            pre_gs[key_id] = {"prev": baseline, "applied": current}

    return targets, current_map, baseline_map, pre_gs, to_set


def plan_systemd_on(
    cfg: Config,
    old_sd: dict[str, dict[str, Any]],
) -> (
    tuple[
        dict[str, str],
        dict[str, tuple[bool, str]],
        dict[str, dict[str, Any]],
        list[str],
    ]
    | None
):
    """Read live systemd user environment and compute recovery plan without mutating."""
    live = read_systemd_env()
    if live is None:
        return None

    targets = build_proxy_env_map(cfg)
    baselines: dict[str, tuple[bool, str]] = {}
    pre_sd: dict[str, dict[str, Any]] = {}
    set_args: list[str] = []

    for var in PROXY_VARS:
        target = targets[var]
        is_set = var in live
        cur_val = live.get(var, "")
        old_entry = old_sd.get(var)
        is_owned = is_set and value_entry_matches(old_entry, cur_val)

        if old_entry is not None and is_owned:
            b_set = bool(old_entry["prev_set"])
            b_val = str(old_entry["prev"])
        else:
            b_set = is_set
            b_val = cur_val
        baselines[var] = (b_set, b_val)

        if not is_set or cur_val != target:
            set_args.append(f"{var}={target}")

        if is_owned and cur_val != target:
            pre_sd[var] = {
                "prev_set": b_set,
                "prev": b_val,
                "applied": cur_val,
                "pending": target,
            }
        elif not b_set or b_val != target:
            pre_sd[var] = {"prev_set": b_set, "prev": b_val, "applied": target}
        elif is_owned:
            pre_sd[var] = {"prev_set": b_set, "prev": b_val, "applied": cur_val}

    return targets, baselines, pre_sd, set_args


def check_env_file_can_write(paths: Paths, old_state: dict[str, Any] | None) -> bool:
    """Return True if env_file is absent or still matches our recorded snapshot."""
    try:
        existing = read_regular_text(paths.env_file)
    except UnmanagedPathError as exc:
        log_err(str(exc))
        return False
    except OSError as exc:
        log_err(f"Failed to inspect environment file {paths.env_file}: {exc}")
        return False

    if existing is None:
        return True

    old_env_entry = old_state.get("env_file") if old_state is not None else None
    if not existing.startswith(f"{ENV_MARKER}\n") or not env_entry_matches(old_env_entry, existing):
        log_err(f"Refusing to overwrite unmanaged or modified environment file {paths.env_file}.")
        return False
    return True


def cmd_on(paths: Paths, args: list[str]) -> int:
    if len(args) not in (0, 2):
        log_err("Usage: on [host port]")
        return 1
    try:
        cfg = load_config(paths, strict=True)
    except OSError as exc:
        log_err(f"Refusing to use config file {paths.config_file}: {exc}")
        return 1

    should_save_cfg = False
    if len(args) == 2:
        host, port = args[0], args[1]
        if not is_valid_host(host) or not is_valid_port(port):
            log_err("Invalid proxy address (expected host and port 1-65535).")
            return 1
        cfg.host = host
        cfg.port = port
        should_save_cfg = True

    if not has_valid_address(cfg):
        log_err(f"Proxy address is not configured ({paths.config_file}).")
        return 1
    normalized_no_proxy = normalize_no_proxy(cfg.no_proxy)
    if normalized_no_proxy is None:
        log_err(f"Invalid PROXY_NO_PROXY value in {paths.config_file}.")
        return 1
    cfg.no_proxy = normalized_no_proxy

    try:
        old_state = load_state(paths)
    except OSError as exc:
        log_err(f"Refusing to use state file {paths.state_file}: {exc}")
        return 1

    if not check_env_file_can_write(paths, old_state):
        return 1

    old_gs = old_state["gsettings"] if old_state is not None else {}
    old_sd = old_state["systemd"] if old_state is not None else {}
    old_env_entry = old_state["env_file"] if old_state is not None else None
    new_env_content = render_env_file(cfg)

    # Phase 1: Plan all recovery snapshots before mutating any file or desktop setting.
    use_systemd = shutil.which("systemctl") is not None
    sd_plan = None
    if use_systemd:
        sd_plan = plan_systemd_on(cfg, old_sd)
        if sd_plan is None:
            log_err("Aborting activation: unable to read systemd user environment.")
            return 1

    use_gsettings = has_gsettings()
    gs_plan = None
    if use_gsettings:
        gs_plan = plan_gsettings_on(cfg, old_gs)
        if gs_plan is None:
            log_err("Aborting activation: unable to read GNOME proxy settings.")
            return 1

    if should_save_cfg:
        try:
            save_config(paths, cfg)
        except OSError as exc:
            log_err(f"Failed to write config file {paths.config_file}: {exc}")
            return 1

    pre_state = empty_state()
    pre_state["active"] = True
    if isinstance(old_env_entry, dict) and isinstance(old_env_entry.get("applied_content"), str):
        old_applied_env = old_env_entry["applied_content"]
        if old_applied_env != new_env_content:
            pre_state["env_file"] = {
                "applied_content": old_applied_env,
                "pending_content": new_env_content,
            }
        else:
            pre_state["env_file"] = {"applied_content": new_env_content}
    else:
        pre_state["env_file"] = {"applied_content": new_env_content}
    pre_state["systemd"] = sd_plan[2] if sd_plan is not None else {}
    pre_state["gsettings"] = gs_plan[3] if gs_plan is not None else {}

    # Phase 2: Persist recovery snapshot BEFORE changing any live file or desktop setting.
    try:
        save_state(paths, pre_state)
    except OSError as exc:
        log_err(f"Failed to persist recovery state {paths.state_file}: {exc}")
        return 1

    # Phase 3: Apply live changes and reconcile actual resulting state.
    had_error = False
    final_state = empty_state()
    final_state["active"] = True

    try:
        atomic_write_regular(
            paths.env_file,
            new_env_content,
            allow_existing=(
                lambda existing: (
                    existing.startswith(f"{ENV_MARKER}\n")
                    and env_entry_matches(old_env_entry, existing)
                )
            ),
        )
        final_state["env_file"] = {"applied_content": new_env_content}
    except OSError as exc:
        log_err(f"Failed to write environment file {paths.env_file}: {exc}")
        try:
            if old_state is None:
                remove_state_file(paths)
            else:
                save_state(paths, old_state)
        except OSError as state_exc:
            log_err(f"Failed to rollback recovery state {paths.state_file}: {state_exc}")
        return 1

    if sd_plan is not None:
        _, sd_baselines, _, set_args = sd_plan
        reload_args = ["systemctl", "--user", "daemon-reload"]
        reload_proc = run_cmd(reload_args)
        if reload_proc.returncode != 0:
            log_err(format_cmd_err(reload_args, reload_proc))
            had_error = True

        if set_args:
            set_cmd = ["systemctl", "--user", "set-environment", *set_args]
            set_proc = run_cmd(set_cmd)
            if set_proc.returncode == 0:
                if shutil.which("dbus-update-activation-environment") is not None:
                    dbus_cmd = ["dbus-update-activation-environment", "--systemd", *set_args]
                    dbus_proc = run_cmd(dbus_cmd)
                    if dbus_proc.returncode != 0:
                        log_err(format_cmd_err(dbus_cmd, dbus_proc))
                        had_error = True
            else:
                log_err(format_cmd_err(set_cmd, set_proc))
                had_error = True

        post_live = read_systemd_env()
        if post_live is not None:
            final_sd: dict[str, dict[str, Any]] = {}
            for var in PROXY_VARS:
                b_set, b_val = sd_baselines[var]
                if var in post_live and (not b_set or b_val != post_live[var]):
                    final_sd[var] = {
                        "prev_set": b_set,
                        "prev": b_val,
                        "applied": post_live[var],
                    }
            final_state["systemd"] = final_sd
        else:
            final_state["systemd"] = pre_state["systemd"]
            had_error = True

    if gs_plan is not None:
        gs_targets, gs_current, gs_baselines, _, to_set = gs_plan
        to_set_ids = {f"{s} {k}" for s, k in to_set}
        final_gs: dict[str, dict[str, str]] = {}

        for schema, key in GSETTINGS_KEYS:
            key_id = f"{schema} {key}"
            baseline = gs_baselines[key_id]
            target = gs_targets[key_id]
            if key_id in to_set_ids:
                if not gsettings_set(schema, key, target):
                    had_error = True
                    old_entry = old_gs.get(key_id)
                    if old_entry is not None and value_entry_matches(old_entry, gs_current[key_id]):
                        final_gs[key_id] = {"prev": baseline, "applied": gs_current[key_id]}
                    continue
                actual = gsettings_get(schema, key) or target
            else:
                actual = gs_current[key_id]

            if baseline != actual:
                final_gs[key_id] = {"prev": baseline, "applied": actual}
        final_state["gsettings"] = final_gs

    # Phase 4: Reconcile saved recovery state if anything differed from the pre-write plan.
    if final_state != pre_state:
        has_any_managed = bool(
            final_state["env_file"] or final_state["systemd"] or final_state["gsettings"]
        )
        try:
            if not has_any_managed and old_state is None and had_error:
                remove_state_file(paths)
            else:
                save_state(paths, final_state)
        except OSError as exc:
            log_err(f"Failed to reconcile recovery state {paths.state_file}: {exc}")
            had_error = True

    if had_error:
        log_err(
            "Proxy activation completed with errors; desktop settings may be partially updated."
        )
        return 1

    print(f"Proxy enabled (terminal + systemd GUI + GSettings): {cfg.host}:{cfg.port}")
    return 0


def cmd_off(paths: Paths) -> int:
    try:
        state = load_state(paths)
    except UnmanagedPathError as exc:
        log_warn(f"Leaving unmanaged state file untouched ({exc}).")
        return 1
    except OSError as exc:
        log_err(f"Failed to read state file {paths.state_file}: {exc}")
        return 1

    if state is None:
        # Inactive: never touch GSettings or systemd, and warn if an unmanaged env file exists.
        try:
            if paths.env_file.is_symlink() or paths.env_file.exists():
                log_warn(f"Leaving unmanaged environment file {paths.env_file} untouched.")
        except OSError:
            pass
        print("Proxy disabled (terminal + systemd GUI + GSettings)")
        return 0

    had_error = False
    removed_env = False
    remaining = empty_state()
    remaining["active"] = True

    # 1. Remove plugin-owned environment.d file only if unmodified since activation.
    env_entry = state.get("env_file")
    if isinstance(env_entry, dict):
        try:
            existing = read_regular_text(paths.env_file)
        except UnmanagedPathError:
            log_warn(f"Leaving unmanaged environment file {paths.env_file} untouched.")
        except OSError as exc:
            log_err(f"Failed to inspect environment file {paths.env_file}: {exc}")
            remaining["env_file"] = env_entry
            had_error = True
        else:
            if existing is not None:
                if existing.startswith(f"{ENV_MARKER}\n") and env_entry_matches(
                    env_entry, existing
                ):
                    try:
                        paths.env_file.unlink()
                        removed_env = True
                    except OSError as exc:
                        log_err(f"Failed to remove environment file {paths.env_file}: {exc}")
                        remaining["env_file"] = env_entry
                        had_error = True
                else:
                    log_warn(f"Leaving modified environment file {paths.env_file} untouched.")
    elif paths.env_file.is_symlink() or paths.env_file.exists():
        log_warn(f"Leaving unmanaged environment file {paths.env_file} untouched.")

    # 2. Restore systemd user environment variables that still match what the plugin applied.
    sd_entries: dict[str, dict[str, Any]] = state.get("systemd", {})
    if sd_entries:
        if shutil.which("systemctl") is None:
            log_err("Cannot restore systemd proxy variables: 'systemctl' is unavailable.")
            remaining["systemd"] = dict(sd_entries)
            had_error = True
        else:
            live_sd = read_systemd_env()
            if live_sd is None:
                remaining["systemd"] = dict(sd_entries)
                had_error = True
            else:
                restore_set_args: list[str] = []
                restore_set_vars: list[str] = []
                restore_unset_vars: list[str] = []
                for var in PROXY_VARS:
                    entry = sd_entries.get(var)
                    if entry is None:
                        continue
                    if var not in live_sd or not value_entry_matches(entry, live_sd[var]):
                        continue
                    if entry["prev_set"]:
                        restore_set_args.append(f"{var}={entry['prev']}")
                        restore_set_vars.append(var)
                    else:
                        restore_unset_vars.append(var)

                reload_args = ["systemctl", "--user", "daemon-reload"]
                reload_proc = run_cmd(reload_args)
                if reload_proc.returncode != 0:
                    log_err(format_cmd_err(reload_args, reload_proc))
                    had_error = True

                rem_sd: dict[str, dict[str, Any]] = {}
                if restore_set_args:
                    set_cmd = ["systemctl", "--user", "set-environment", *restore_set_args]
                    set_proc = run_cmd(set_cmd)
                    if set_proc.returncode == 0:
                        if shutil.which("dbus-update-activation-environment") is not None:
                            dbus_cmd = [
                                "dbus-update-activation-environment",
                                "--systemd",
                                *restore_set_args,
                            ]
                            dbus_proc = run_cmd(dbus_cmd)
                            if dbus_proc.returncode != 0:
                                log_err(format_cmd_err(dbus_cmd, dbus_proc))
                                had_error = True
                    else:
                        log_err(format_cmd_err(set_cmd, set_proc))
                        had_error = True
                        for var in restore_set_vars:
                            rem_sd[var] = dict(sd_entries[var])

                if restore_unset_vars:
                    unset_cmd = ["systemctl", "--user", "unset-environment", *restore_unset_vars]
                    unset_proc = run_cmd(unset_cmd)
                    if unset_proc.returncode != 0:
                        log_err(format_cmd_err(unset_cmd, unset_proc))
                        had_error = True
                        for var in restore_unset_vars:
                            rem_sd[var] = dict(sd_entries[var])

                remaining["systemd"] = rem_sd
    elif removed_env and shutil.which("systemctl") is not None:
        reload_proc = run_cmd(["systemctl", "--user", "daemon-reload"])
        if reload_proc.returncode != 0:
            log_warn(format_cmd_err(["systemctl", "--user", "daemon-reload"], reload_proc))

    # 3. Restore GSettings keys that still match what the plugin applied.
    gs_entries: dict[str, dict[str, str]] = state.get("gsettings", {})
    if gs_entries:
        if not has_gsettings():
            log_err("Cannot restore GNOME proxy settings: 'gsettings' schema is unavailable.")
            remaining["gsettings"] = dict(gs_entries)
            had_error = True
        else:
            mode_entry = gs_entries.get(GSETTINGS_MODE_ID)
            mode_first = mode_entry is not None and mode_entry["prev"] != "'manual'"
            order: list[tuple[str, str]] = []
            if mode_first:
                order.append(("org.gnome.system.proxy", "mode"))
            for schema, key in GSETTINGS_KEYS:
                if (schema, key) != ("org.gnome.system.proxy", "mode"):
                    order.append((schema, key))
            if not mode_first:
                order.append(("org.gnome.system.proxy", "mode"))

            rem_gs: dict[str, dict[str, str]] = {}
            for schema, key in order:
                key_id = f"{schema} {key}"
                entry = gs_entries.get(key_id)
                if entry is None:
                    continue
                current = gsettings_get(schema, key)
                if current is None:
                    log_err(f"Failed to read GSettings key '{key_id}'; leaving it unchanged.")
                    rem_gs[key_id] = dict(entry)
                    had_error = True
                    continue
                if not value_entry_matches(entry, current):
                    continue
                if not gsettings_set(schema, key, entry["prev"]):
                    rem_gs[key_id] = dict(entry)
                    had_error = True
            remaining["gsettings"] = rem_gs

    if had_error:
        try:
            save_state(paths, remaining)
        except OSError as exc:
            log_err(f"Failed to update recovery state {paths.state_file}: {exc}")
        log_err("Proxy deactivation completed with errors; keeping state for retry.")
        return 1

    try:
        remove_state_file(paths)
    except OSError as exc:
        log_err(f"Failed to remove state file {paths.state_file}: {exc}")
        return 1

    print("Proxy disabled (terminal + systemd GUI + GSettings)")
    return 0


def is_active(paths: Paths) -> bool:
    try:
        state = load_state(paths)
    except OSError:
        return False
    return bool(state and state.get("active"))


def cmd_toggle(paths: Paths, args: list[str]) -> int:
    if len(args) not in (0, 2):
        log_err("Usage: toggle [host port]")
        return 1
    if is_active(paths):
        return cmd_off(paths)
    return cmd_on(paths, args)


def cmd_state(paths: Paths) -> int:
    cfg = load_config(paths)
    print("on" if is_active(paths) else "off")
    print(f"{cfg.host}:{cfg.port}" if has_valid_address(cfg) else "")
    return 0


def cmd_address(paths: Paths) -> int:
    cfg = load_config(paths)
    if has_valid_address(cfg):
        print(f"{cfg.host}:{cfg.port}")
    return 0


def cmd_set_address(paths: Paths, args: list[str]) -> int:
    if len(args) != 2:
        log_err("Usage: set-address <host> <port>")
        return 1
    host, port = args[0], args[1]
    if not is_valid_host(host) or not is_valid_port(port):
        log_err("Invalid proxy address (expected host and port 1-65535).")
        return 1
    try:
        cfg = load_config(paths, strict=True)
    except OSError as exc:
        log_err(f"Refusing to use config file {paths.config_file}: {exc}")
        return 1
    cfg.host = host
    cfg.port = port
    try:
        save_config(paths, cfg)
    except OSError as exc:
        log_err(f"Failed to write config file {paths.config_file}: {exc}")
        return 1
    return 0


def cmd_clear_address(paths: Paths) -> int:
    try:
        cfg = load_config(paths, strict=True)
    except OSError as exc:
        log_err(f"Refusing to use config file {paths.config_file}: {exc}")
        return 1
    cfg.host = ""
    cfg.port = ""
    try:
        save_config(paths, cfg)
    except OSError as exc:
        log_err(f"Failed to write config file {paths.config_file}: {exc}")
        return 1
    return 0


def cmd_edit_config(paths: Paths, args: list[str]) -> int:
    if len(args) not in (0, 2):
        log_err("Usage: edit-config [host port]")
        return 1
    try:
        assert_not_symlink_or_nonregular(paths.config_file)
    except OSError as exc:
        log_err(f"Refusing to open config file {paths.config_file}: {exc}")
        return 1
    if len(args) == 2:
        if cmd_set_address(paths, args) != 0:
            return 1
    elif not paths.config_file.exists():
        cfg = load_config(paths)
        try:
            save_config(paths, cfg)
        except OSError as exc:
            log_err(f"Failed to write config file {paths.config_file}: {exc}")
            return 1

    if shutil.which("omarchy-launch-editor") is not None:
        proc = run_cmd(["omarchy-launch-editor", str(paths.config_file)])
        if proc.returncode != 0:
            log_err(f"Failed to open {paths.config_file} with omarchy-launch-editor.")
            return 1
        return 0
    if shutil.which("xdg-open") is not None:
        subprocess.Popen(  # noqa: S603
            ["xdg-open", str(paths.config_file)],  # noqa: S607
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return 0
    log_err("No default editor launcher found (omarchy-launch-editor or xdg-open).")
    return 1


def build_curl_env(paths: Paths) -> dict[str, str]:
    env = dict(os.environ)
    cfg = load_config(paths)
    normalized = normalize_no_proxy(cfg.no_proxy)
    if is_active(paths) and has_valid_address(cfg) and normalized is not None:
        cfg.no_proxy = normalized
        env.update(build_proxy_env_map(cfg))
    return env


def fetch_ipinfo(paths: Paths, timeout: int) -> dict[str, Any] | None:
    args = [
        "curl",
        "-fsS",
        "-m",
        str(timeout),
        "--max-filesize",
        "65536",
        "https://ipinfo.io/json",
    ]
    proc = run_cmd(args, env=build_curl_env(paths))
    if proc.returncode != 0:
        err = proc.stderr.replace("\n", " ").strip()
        suffix = f": {err[:160]}" if err else ""
        log_err(f"Exit IP lookup failed{suffix}")
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        log_err("Exit IP response was not valid JSON.")
        return None
    return data if isinstance(data, dict) else None


def cmd_ip(paths: Paths) -> int:
    data = fetch_ipinfo(paths, timeout=5)
    if data is None:
        return 1
    ip = sanitize_terminal_text(data.get("ip"), max_len=64)
    if not ip:
        log_err("Exit IP response did not contain an IP address.")
        return 1
    loc = " ".join(
        part
        for field in ("country", "city")
        if (part := sanitize_terminal_text(data.get(field), max_len=40))
    )
    out = f"{ip} ({loc})" if loc else ip
    print(out[:80])
    return 0


def cmd_status(paths: Paths) -> int:
    cfg = load_config(paths)
    if has_valid_address(cfg):
        print(f"Configured target: {cfg.host}:{cfg.port}")
    else:
        print("Configured target: (empty)")

    term_proxy = os.environ.get("http_proxy", "")
    print(f"Terminal proxy:    ON ({term_proxy})" if term_proxy else "Terminal proxy:    OFF")

    gui_proxy = ""
    if shutil.which("systemctl") is not None:
        proc = run_cmd(["systemctl", "--user", "show-environment"])
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if line.startswith("http_proxy="):
                    gui_proxy = line.split("=", 1)[1]
                    break
    print(f"GUI proxy:         ON ({gui_proxy})" if gui_proxy else "GUI proxy:         OFF")

    if has_gsettings():
        g_mode = (gsettings_get("org.gnome.system.proxy", "mode") or "").strip("'")
        if g_mode == "manual":
            g_host = (gsettings_get("org.gnome.system.proxy.http", "host") or "").strip("'")
            g_port = gsettings_get("org.gnome.system.proxy.http", "port") or ""
            print(f"GSettings proxy:   ON ({g_host}:{g_port})")
        else:
            print(f"GSettings proxy:   OFF ({g_mode})")

    data = fetch_ipinfo(paths, timeout=8)
    ip = sanitize_terminal_text(data.get("ip"), max_len=64) if data is not None else ""
    if data is not None and ip:
        loc = " ".join(
            part
            for field in ("country", "region", "city")
            if (part := sanitize_terminal_text(data.get(field), max_len=40))
        )
        org = sanitize_terminal_text(data.get("org") or "Unknown", max_len=80) or "Unknown"
        print(f"Exit IP:           {ip}")
        print(f"Location:          {loc}")
        print(f"ISP:               {org}")
    else:
        print("Exit IP:           lookup failed")
    return 0


def cmd_shell_env(paths: Paths) -> int:
    """Machine-readable helper for the thin proxy.sh shell wrapper."""
    cfg = load_config(paths)
    normalized = normalize_no_proxy(cfg.no_proxy)
    if is_active(paths) and has_valid_address(cfg) and normalized is not None:
        cfg.no_proxy = normalized
        env_map = build_proxy_env_map(cfg)
        print("on")
        for var in PROXY_VARS:
            print(f"{var}={env_map[var]}")
    else:
        print("off")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    cmd = args[0] if args else "status"
    rest = args[1:]
    paths = get_paths()

    no_arg_cmds: dict[str, Callable[[Paths], int]] = {
        "off": cmd_off,
        "status": cmd_status,
        "state": cmd_state,
        "address": cmd_address,
        "clear-address": cmd_clear_address,
        "ip": cmd_ip,
        "shell-env": cmd_shell_env,
    }
    if cmd in no_arg_cmds:
        if rest:
            log_err(f"Unexpected arguments for '{cmd}'.")
            return 1
        return no_arg_cmds[cmd](paths)
    if cmd == "on":
        return cmd_on(paths, rest)
    if cmd == "toggle":
        return cmd_toggle(paths, rest)
    if cmd == "set-address":
        return cmd_set_address(paths, rest)
    if cmd == "edit-config":
        return cmd_edit_config(paths, rest)

    print(
        f"Usage: {sys.argv[0]} {{on [host port]|off|toggle|status|state|address|"
        "set-address <host> <port>|clear-address|edit-config [host port]|ip}",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
