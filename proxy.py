#!/usr/bin/env python3
"""Self-contained proxy switch backend for Omarchy bar & terminal."""

from __future__ import annotations

import errno
import fcntl
import ipaddress
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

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


class ValidationError(ValueError):
    """Raised when user or configuration input fails strict validation."""


class UnmanagedPathError(OSError):
    """Raised when a path is a symlink, non-regular file, or not owned by this plugin."""


def log_warn(msg: str) -> None:
    print(f"{LOG_PREFIX} WARN: {msg}", file=sys.stderr)


def log_err(msg: str) -> None:
    print(f"{LOG_PREFIX} ERROR: {msg}", file=sys.stderr)


def sanitize_terminal_text(val: object, max_len: int = 80) -> str:
    text = _CTRL_RE.sub(" ", _ANSI_CSI_RE.sub("", str(val or "")))
    return " ".join(text.split())[:max_len]


# ---------------------------------------------------------------------------
# Validated Value Objects ("Parse, don't validate")
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProxyHost:
    """Validated IPv4 address, bracketed IPv6 literal, or DNS hostname."""

    value: str

    def __post_init__(self) -> None:
        host = self.value
        if not host or "\n" in host or "\r" in host:
            raise ValidationError("Invalid proxy host.")
        if host.startswith("[") and host.endswith("]"):
            inner = host[1:-1]
            if not inner or "%" in inner or len(inner) > 45:
                raise ValidationError(f"Invalid IPv6 proxy host: {host}")
            try:
                ipaddress.IPv6Address(inner)
            except ValueError as exc:
                raise ValidationError(f"Invalid IPv6 proxy host: {host}") from exc
            return
        if len(host) > 253 or host.startswith(("-", ".")) or host.endswith(".") or ".." in host:
            raise ValidationError(f"Invalid proxy host: {host}")
        if _ALL_DIGITS_DOTS_RE.fullmatch(host):
            try:
                ipaddress.IPv4Address(host)
            except ValueError as exc:
                raise ValidationError(f"Invalid IPv4 proxy host: {host}") from exc
            return
        if not all(_LABEL_RE.fullmatch(label) for label in host.split(".")):
            raise ValidationError(f"Invalid proxy host: {host}")

    @property
    def gsettings_literal(self) -> str:
        raw = self.value[1:-1] if self.value.startswith("[") else self.value
        escaped = raw.replace("\\", "\\\\").replace("'", "\\'")
        return f"'{escaped}'"


@dataclass(frozen=True)
class ProxyPort:
    """Validated TCP port in range 1-65535."""

    value: int

    def __post_init__(self) -> None:
        if not isinstance(self.value, int) or not (1 <= self.value <= 65535):
            raise ValidationError("Invalid proxy port (expected 1-65535).")

    @classmethod
    def parse(cls, raw: str) -> ProxyPort:
        if "\n" in raw or "\r" in raw or not _PORT_RE.fullmatch(raw):
            raise ValidationError("Invalid proxy port (expected 1-65535).")
        return cls(int(raw))

    @property
    def text(self) -> str:
        return str(self.value)


@dataclass(frozen=True)
class ProxyEndpoint:
    """Validated proxy host:port pair."""

    host: ProxyHost
    port: ProxyPort

    @classmethod
    def parse(cls, host: str, port: str) -> ProxyEndpoint:
        try:
            return cls(ProxyHost(host), ProxyPort.parse(port))
        except ValidationError as exc:
            raise ValidationError(
                "Invalid proxy address (expected host and port 1-65535)."
            ) from exc

    @property
    def address(self) -> str:
        return f"{self.host.value}:{self.port.text}"

    @property
    def http_url(self) -> str:
        return f"http://{self.address}"

    @property
    def socks_url(self) -> str:
        return f"socks5://{self.address}"


@dataclass(frozen=True)
class NoProxyList:
    """Validated and normalized comma-separated no_proxy entries."""

    items: tuple[str, ...]

    def __post_init__(self) -> None:
        for item in self.items:
            if not item or len(item) > 255 or item.startswith("-"):
                raise ValidationError(f"Invalid PROXY_NO_PROXY entry: {item!r}")
            if not _NO_PROXY_ITEM_RE.fullmatch(item):
                raise ValidationError(f"Invalid PROXY_NO_PROXY entry: {item!r}")
            if "/" in item:
                try:
                    ipaddress.ip_network(item, strict=False)
                except ValueError as exc:
                    raise ValidationError(f"Invalid PROXY_NO_PROXY CIDR: {item!r}") from exc

    @classmethod
    def parse(cls, raw: str) -> NoProxyList:
        if "\n" in raw or "\r" in raw or len(raw) > 2048:
            raise ValidationError("Invalid PROXY_NO_PROXY value.")
        items = tuple(part.strip() for part in raw.split(",") if part.strip())
        return cls(items)

    @property
    def env_value(self) -> str:
        return ",".join(self.items)

    @property
    def gsettings_literal(self) -> str:
        if not self.items:
            return "@as []"
        formatted: list[str] = []
        for item in self.items:
            pattern = f"*{item}" if item.startswith(".") else item
            escaped = pattern.replace("\\", "\\\\").replace("'", "\\'")
            formatted.append(f"'{escaped}'")
        return "[" + ", ".join(formatted) + "]"


@dataclass(frozen=True)
class ProxyTarget:
    """Complete, guaranteed-valid proxy target ready to apply to all layers."""

    endpoint: ProxyEndpoint
    no_proxy: NoProxyList

    def env_map(self) -> dict[str, str]:
        h = self.endpoint.http_url
        s = self.endpoint.socks_url
        n = self.no_proxy.env_value
        return {
            "http_proxy": h,
            "https_proxy": h,
            "all_proxy": s,
            "no_proxy": n,
            "HTTP_PROXY": h,
            "HTTPS_PROXY": h,
            "ALL_PROXY": s,
            "NO_PROXY": n,
        }

    def render_env_file(self) -> str:
        values = self.env_map()
        lines = [
            ENV_MARKER,
            "# Persistent proxy environment for terminal, user services, and GUI launches.",
            *(f"{var}={values[var]}" for var in PROXY_VARS),
        ]
        return "\n".join(lines) + "\n"

    def gsettings_targets(self) -> dict[str, str]:
        g_host = self.endpoint.host.gsettings_literal
        g_port = self.endpoint.port.text
        return {
            "org.gnome.system.proxy.http host": g_host,
            "org.gnome.system.proxy.http port": g_port,
            "org.gnome.system.proxy.https host": g_host,
            "org.gnome.system.proxy.https port": g_port,
            "org.gnome.system.proxy.socks host": g_host,
            "org.gnome.system.proxy.socks port": g_port,
            "org.gnome.system.proxy ignore-hosts": self.no_proxy.gsettings_literal,
            "org.gnome.system.proxy mode": "'manual'",
        }


@dataclass(frozen=True)
class ProxyConfig:
    """Persisted user configuration from ~/.config/proxy-switch/env."""

    endpoint: ProxyEndpoint | None = None
    no_proxy_raw: str = DEFAULT_NO_PROXY

    @classmethod
    def parse_text(cls, raw: str) -> ProxyConfig:
        host = ""
        port = ""
        no_proxy_raw = DEFAULT_NO_PROXY
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, val = (p.strip() for p in stripped.split("=", 1))
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if key == "PROXY_HOST":
                host = val
            elif key == "PROXY_PORT":
                port = val
            elif key == "PROXY_NO_PROXY" and val:
                no_proxy_raw = val

        endpoint: ProxyEndpoint | None = None
        if host and port:
            try:
                endpoint = ProxyEndpoint.parse(host, port)
            except ValidationError:
                endpoint = None
        return cls(endpoint=endpoint, no_proxy_raw=no_proxy_raw)

    def with_endpoint(self, endpoint: ProxyEndpoint | None) -> ProxyConfig:
        return ProxyConfig(endpoint=endpoint, no_proxy_raw=self.no_proxy_raw)

    def resolve_target(self, config_path: Path) -> ProxyTarget:
        if self.endpoint is None:
            raise ValidationError(f"Proxy address is not configured ({config_path}).")
        try:
            no_proxy = NoProxyList.parse(self.no_proxy_raw)
        except ValidationError as exc:
            raise ValidationError(f"Invalid PROXY_NO_PROXY value in {config_path}.") from exc
        return ProxyTarget(endpoint=self.endpoint, no_proxy=no_proxy)

    def render_text(self) -> str:
        host = self.endpoint.host.value if self.endpoint is not None else ""
        port = self.endpoint.port.text if self.endpoint is not None else ""
        return (
            "# Proxy Switch configuration\n"
            f"PROXY_HOST={host}\n"
            f"PROXY_PORT={port}\n"
            f"PROXY_NO_PROXY={self.no_proxy_raw}\n"
        )


@dataclass(frozen=True)
class Paths:
    """Validated XDG-compliant runtime paths."""

    config_file: Path
    state_file: Path
    env_file: Path
    lock_file: Path

    @staticmethod
    def _xdg_dir(env_var: str, fallback: Path) -> Path:
        raw = os.environ.get(env_var, "")
        if raw and "\x00" not in raw:
            candidate = Path(raw)
            if candidate.is_absolute():
                return candidate
        return fallback

    @classmethod
    def from_env(cls) -> Paths:
        home = Path.home()
        config_home = cls._xdg_dir("XDG_CONFIG_HOME", home / ".config")
        state_home = cls._xdg_dir("XDG_STATE_HOME", home / ".local" / "state")
        return cls(
            config_file=config_home / "proxy-switch" / "env",
            state_file=state_home / "proxy-switch" / "state.json",
            env_file=config_home / "environment.d" / "90-shicdev-proxy-switch.conf",
            lock_file=state_home / "proxy-switch" / "lock",
        )


# ---------------------------------------------------------------------------
# Strongly-Typed Recovery State & WAL Records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EnvFileRecord:
    """Snapshot of the plugin-owned environment.d file (with optional WAL pending content)."""

    applied_content: str
    pending_content: str | None = None

    def matches(self, content: str) -> bool:
        if not content.startswith(f"{ENV_MARKER}\n"):
            return False
        return content == self.applied_content or (
            self.pending_content is not None and content == self.pending_content
        )

    def plan_update(self, new_content: str) -> EnvFileRecord:
        if self.applied_content == new_content:
            return EnvFileRecord(applied_content=new_content)
        return EnvFileRecord(applied_content=self.applied_content, pending_content=new_content)

    def to_dict(self) -> dict[str, str]:
        out = {"applied_content": self.applied_content}
        if self.pending_content is not None:
            out["pending_content"] = self.pending_content
        return out

    @classmethod
    def from_dict(cls, raw: object) -> EnvFileRecord | None:
        if not isinstance(raw, dict):
            return None
        applied = raw.get("applied_content")
        pending = raw.get("pending_content")
        if not isinstance(applied, str):
            return None
        return cls(
            applied_content=applied,
            pending_content=pending if isinstance(pending, str) else None,
        )


@dataclass(frozen=True)
class GSettingsRecord:
    """Rollback record for a single GSettings key."""

    prev: str
    applied: str
    pending: str | None = None

    def matches(self, current: str) -> bool:
        return current == self.applied or (self.pending is not None and current == self.pending)

    def to_dict(self) -> dict[str, str]:
        out = {"prev": self.prev, "applied": self.applied}
        if self.pending is not None:
            out["pending"] = self.pending
        return out

    @classmethod
    def from_dict(cls, raw: object) -> GSettingsRecord | None:
        if not isinstance(raw, dict):
            return None
        prev = raw.get("prev")
        applied = raw.get("applied")
        pending = raw.get("pending")
        if not isinstance(prev, str) or not isinstance(applied, str):
            return None
        return cls(
            prev=prev, applied=applied, pending=pending if isinstance(pending, str) else None
        )


@dataclass(frozen=True)
class SystemdRecord:
    """Rollback record for a single systemd user environment variable."""

    prev_set: bool
    prev: str
    applied: str
    pending: str | None = None

    def matches(self, current: str) -> bool:
        return current == self.applied or (self.pending is not None and current == self.pending)

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {
            "prev_set": self.prev_set,
            "prev": self.prev,
            "applied": self.applied,
        }
        if self.pending is not None:
            out["pending"] = self.pending
        return out

    @classmethod
    def from_dict(cls, raw: object) -> SystemdRecord | None:
        if not isinstance(raw, dict):
            return None
        prev_set = raw.get("prev_set")
        prev = raw.get("prev")
        applied = raw.get("applied")
        pending = raw.get("pending")
        if (
            not isinstance(prev_set, bool)
            or not isinstance(prev, str)
            or not isinstance(applied, str)
        ):
            return None
        return cls(
            prev_set=prev_set,
            prev=prev,
            applied=applied,
            pending=pending if isinstance(pending, str) else None,
        )


@dataclass(frozen=True)
class RecoveryState:
    """Unified persisted rollback state for all managed layers."""

    active: bool = False
    env_file: EnvFileRecord | None = None
    gsettings: dict[str, GSettingsRecord] = field(default_factory=dict)
    systemd: dict[str, SystemdRecord] = field(default_factory=dict)

    def has_managed_entries(self) -> bool:
        return bool(self.env_file or self.gsettings or self.systemd)

    def can_overwrite_env(self, existing: str) -> bool:
        return self.env_file is not None and self.env_file.matches(existing)

    def to_json(self) -> str:
        payload: dict[str, object] = {
            "managed_by": STATE_MANAGED_BY,
            "version": STATE_VERSION,
            "active": self.active,
            "env_file": self.env_file.to_dict() if self.env_file is not None else None,
            "gsettings": {k: v.to_dict() for k, v in self.gsettings.items()},
            "systemd": {k: v.to_dict() for k, v in self.systemd.items()},
        }
        return json.dumps(payload, indent=2, sort_keys=True) + "\n"

    @staticmethod
    def is_owned_json(raw: str) -> bool:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return False
        return (
            isinstance(data, dict)
            and data.get("managed_by") == STATE_MANAGED_BY
            and data.get("version") == STATE_VERSION
        )

    @classmethod
    def from_json(cls, raw: str, path: Path) -> RecoveryState:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise UnmanagedPathError(f"Invalid or unmanaged state file: {path}") from exc
        if (
            not isinstance(data, dict)
            or data.get("managed_by") != STATE_MANAGED_BY
            or data.get("version") != STATE_VERSION
        ):
            raise UnmanagedPathError(f"Unmanaged state file: {path}")

        env_file = EnvFileRecord.from_dict(data.get("env_file"))
        gsettings: dict[str, GSettingsRecord] = {}
        raw_gs = data.get("gsettings")
        if isinstance(raw_gs, dict):
            for key_id, entry in raw_gs.items():
                if key_id in GSETTINGS_KEY_IDS:
                    rec = GSettingsRecord.from_dict(entry)
                    if rec is not None:
                        gsettings[key_id] = rec

        systemd: dict[str, SystemdRecord] = {}
        raw_sd = data.get("systemd")
        if isinstance(raw_sd, dict):
            for var, entry in raw_sd.items():
                if var in PROXY_VARS:
                    rec_sd = SystemdRecord.from_dict(entry)
                    if rec_sd is not None:
                        systemd[var] = rec_sd

        return cls(
            active=bool(data.get("active", False)),
            env_file=env_file,
            gsettings=gsettings,
            systemd=systemd,
        )


@dataclass(frozen=True)
class _SystemdPlan:
    baselines: dict[str, tuple[bool, str]]
    pre_records: dict[str, SystemdRecord]
    set_args: tuple[str, ...]


@dataclass(frozen=True)
class _GSettingsPlan:
    targets: dict[str, str]
    current: dict[str, str]
    baselines: dict[str, str]
    pre_records: dict[str, GSettingsRecord]
    to_set: frozenset[str]


# ---------------------------------------------------------------------------
# Safe File I/O & Subprocess Primitives
# ---------------------------------------------------------------------------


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
    return None if (not val or "\n" in val) else val


def gsettings_set(schema: str, key: str, value: str) -> bool:
    args = ["gsettings", "set", schema, key, value]
    proc = run_cmd(args)
    if proc.returncode != 0:
        log_err(format_cmd_err(args, proc))
        return False
    return True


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


# ---------------------------------------------------------------------------
# State-Machine Controller
# ---------------------------------------------------------------------------


class ProxySwitch:
    """Encapsulates all config, recovery state, and desktop proxy transitions."""

    def __init__(self, paths: Paths) -> None:
        self.paths = paths

    # -- Persistence helpers --

    def load_config(self, *, strict: bool = False) -> ProxyConfig:
        try:
            raw = read_regular_text(self.paths.config_file)
        except OSError:
            if strict:
                raise
            return ProxyConfig()
        return ProxyConfig.parse_text(raw) if raw is not None else ProxyConfig()

    def save_config(self, cfg: ProxyConfig) -> None:
        atomic_write_regular(self.paths.config_file, cfg.render_text())

    def load_state(self) -> RecoveryState | None:
        raw = read_regular_text(self.paths.state_file)
        if raw is None:
            return None
        return RecoveryState.from_json(raw, self.paths.state_file)

    def save_state(self, state: RecoveryState) -> None:
        atomic_write_regular(
            self.paths.state_file,
            state.to_json(),
            allow_existing=RecoveryState.is_owned_json,
        )

    def remove_state(self) -> None:
        raw = read_regular_text(self.paths.state_file)
        if raw is None:
            return
        if not RecoveryState.is_owned_json(raw):
            raise UnmanagedPathError(
                f"Refusing to remove unmanaged state file: {self.paths.state_file}"
            )
        self.paths.state_file.unlink()

    def is_active(self) -> bool:
        try:
            state = self.load_state()
        except OSError:
            return False
        return bool(state and state.active)

    @contextmanager
    def _mutation_lock(self) -> Generator[None]:
        assert_not_symlink_or_nonregular(self.paths.lock_file)
        self.paths.lock_file.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.paths.lock_file, flags, 0o600)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EISDIR):
                raise UnmanagedPathError(
                    f"Refusing to use non-regular or symlink lock file: {self.paths.lock_file}"
                ) from exc
            raise
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise UnmanagedPathError(
                    f"Refusing to use non-regular lock file: {self.paths.lock_file}"
                )
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    # -- Layer planning & application --

    def _check_env_writable(self, old_state: RecoveryState | None) -> bool:
        try:
            existing = read_regular_text(self.paths.env_file)
        except UnmanagedPathError as exc:
            log_err(str(exc))
            return False
        except OSError as exc:
            log_err(f"Failed to inspect environment file {self.paths.env_file}: {exc}")
            return False
        if existing is None:
            return True
        if old_state is None or not old_state.can_overwrite_env(existing):
            log_err(
                f"Refusing to overwrite unmanaged or modified environment file "
                f"{self.paths.env_file}."
            )
            return False
        return True

    @staticmethod
    def _plan_systemd(
        target: ProxyTarget,
        old_sd: dict[str, SystemdRecord],
    ) -> _SystemdPlan | None:
        live = read_systemd_env()
        if live is None:
            return None
        targets = target.env_map()
        baselines: dict[str, tuple[bool, str]] = {}
        pre_records: dict[str, SystemdRecord] = {}
        set_args: list[str] = []

        for var in PROXY_VARS:
            want = targets[var]
            is_set = var in live
            cur = live.get(var, "")
            old = old_sd.get(var)
            owned = old is not None and is_set and old.matches(cur)

            b_set, b_val = (
                (old.prev_set, old.prev) if (old is not None and owned) else (is_set, cur)
            )
            baselines[var] = (b_set, b_val)

            if not is_set or cur != want:
                set_args.append(f"{var}={want}")

            if owned and cur != want:
                pre_records[var] = SystemdRecord(b_set, b_val, applied=cur, pending=want)
            elif not b_set or b_val != want:
                pre_records[var] = SystemdRecord(b_set, b_val, applied=want)
            elif owned:
                pre_records[var] = SystemdRecord(b_set, b_val, applied=cur)

        return _SystemdPlan(baselines=baselines, pre_records=pre_records, set_args=tuple(set_args))

    @staticmethod
    def _apply_systemd(
        plan: _SystemdPlan,
        fallback_records: dict[str, SystemdRecord],
    ) -> tuple[dict[str, SystemdRecord], bool]:
        had_error = False
        reload_cmd = ["systemctl", "--user", "daemon-reload"]
        reload_proc = run_cmd(reload_cmd)
        if reload_proc.returncode != 0:
            log_err(format_cmd_err(reload_cmd, reload_proc))
            had_error = True

        if plan.set_args:
            set_cmd = ["systemctl", "--user", "set-environment", *plan.set_args]
            set_proc = run_cmd(set_cmd)
            if set_proc.returncode == 0:
                if shutil.which("dbus-update-activation-environment") is not None:
                    dbus_cmd = ["dbus-update-activation-environment", "--systemd", *plan.set_args]
                    dbus_proc = run_cmd(dbus_cmd)
                    if dbus_proc.returncode != 0:
                        log_err(format_cmd_err(dbus_cmd, dbus_proc))
                        had_error = True
            else:
                log_err(format_cmd_err(set_cmd, set_proc))
                had_error = True

        post_live = read_systemd_env()
        if post_live is None:
            return dict(fallback_records), True

        final_sd: dict[str, SystemdRecord] = {}
        for var in PROXY_VARS:
            b_set, b_val = plan.baselines[var]
            if var in post_live and (not b_set or b_val != post_live[var]):
                final_sd[var] = SystemdRecord(b_set, b_val, applied=post_live[var])
        return final_sd, had_error

    @staticmethod
    def _restore_systemd(
        entries: dict[str, SystemdRecord],
        removed_env: bool,
    ) -> tuple[dict[str, SystemdRecord], bool]:
        if not entries:
            if removed_env and shutil.which("systemctl") is not None:
                proc = run_cmd(["systemctl", "--user", "daemon-reload"])
                if proc.returncode != 0:
                    log_warn(format_cmd_err(["systemctl", "--user", "daemon-reload"], proc))
            return {}, False

        if shutil.which("systemctl") is None:
            log_err("Cannot restore systemd proxy variables: 'systemctl' is unavailable.")
            return dict(entries), True

        live = read_systemd_env()
        if live is None:
            return dict(entries), True

        restore_set_args: list[str] = []
        restore_set_vars: list[str] = []
        restore_unset_vars: list[str] = []
        for var in PROXY_VARS:
            rec = entries.get(var)
            if rec is None or var not in live or not rec.matches(live[var]):
                continue
            if rec.prev_set:
                restore_set_args.append(f"{var}={rec.prev}")
                restore_set_vars.append(var)
            else:
                restore_unset_vars.append(var)

        had_error = False
        reload_cmd = ["systemctl", "--user", "daemon-reload"]
        reload_proc = run_cmd(reload_cmd)
        if reload_proc.returncode != 0:
            log_err(format_cmd_err(reload_cmd, reload_proc))
            had_error = True

        remaining: dict[str, SystemdRecord] = {}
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
                    remaining[var] = entries[var]

        if restore_unset_vars:
            unset_cmd = ["systemctl", "--user", "unset-environment", *restore_unset_vars]
            unset_proc = run_cmd(unset_cmd)
            if unset_proc.returncode != 0:
                log_err(format_cmd_err(unset_cmd, unset_proc))
                had_error = True
                for var in restore_unset_vars:
                    remaining[var] = entries[var]

        return remaining, had_error

    @staticmethod
    def _plan_gsettings(
        target: ProxyTarget,
        old_gs: dict[str, GSettingsRecord],
    ) -> _GSettingsPlan | None:
        targets = target.gsettings_targets()
        current_map: dict[str, str] = {}
        baseline_map: dict[str, str] = {}
        pre_records: dict[str, GSettingsRecord] = {}
        to_set: set[str] = set()

        for schema, key in GSETTINGS_KEYS:
            key_id = f"{schema} {key}"
            want = targets[key_id]
            cur = gsettings_get(schema, key)
            if cur is None:
                log_err(f"Failed to read GSettings key '{key_id}'.")
                return None
            current_map[key_id] = cur

            old = old_gs.get(key_id)
            owned = old is not None and old.matches(cur)
            baseline = old.prev if (old is not None and owned) else cur
            baseline_map[key_id] = baseline

            if cur != want:
                to_set.add(key_id)

            if owned and cur != want:
                pre_records[key_id] = GSettingsRecord(baseline, applied=cur, pending=want)
            elif baseline != want:
                pre_records[key_id] = GSettingsRecord(baseline, applied=want)
            elif owned:
                pre_records[key_id] = GSettingsRecord(baseline, applied=cur)

        return _GSettingsPlan(
            targets=targets,
            current=current_map,
            baselines=baseline_map,
            pre_records=pre_records,
            to_set=frozenset(to_set),
        )

    @staticmethod
    def _apply_gsettings(
        plan: _GSettingsPlan,
        old_gs: dict[str, GSettingsRecord],
    ) -> tuple[dict[str, GSettingsRecord], bool]:
        had_error = False
        final_gs: dict[str, GSettingsRecord] = {}

        for schema, key in GSETTINGS_KEYS:
            key_id = f"{schema} {key}"
            baseline = plan.baselines[key_id]
            want = plan.targets[key_id]
            if key_id in plan.to_set:
                if not gsettings_set(schema, key, want):
                    had_error = True
                    old = old_gs.get(key_id)
                    if old is not None and old.matches(plan.current[key_id]):
                        final_gs[key_id] = GSettingsRecord(baseline, applied=plan.current[key_id])
                    continue
                actual = gsettings_get(schema, key) or want
            else:
                actual = plan.current[key_id]

            if baseline != actual:
                final_gs[key_id] = GSettingsRecord(baseline, applied=actual)

        return final_gs, had_error

    @staticmethod
    def _restore_gsettings(
        entries: dict[str, GSettingsRecord],
    ) -> tuple[dict[str, GSettingsRecord], bool]:
        if not entries:
            return {}, False
        if not has_gsettings():
            log_err("Cannot restore GNOME proxy settings: 'gsettings' schema is unavailable.")
            return dict(entries), True

        mode_rec = entries.get(GSETTINGS_MODE_ID)
        mode_first = mode_rec is not None and mode_rec.prev != "'manual'"
        order: list[tuple[str, str]] = []
        if mode_first:
            order.append(("org.gnome.system.proxy", "mode"))
        for schema, key in GSETTINGS_KEYS:
            if (schema, key) != ("org.gnome.system.proxy", "mode"):
                order.append((schema, key))
        if not mode_first:
            order.append(("org.gnome.system.proxy", "mode"))

        had_error = False
        remaining: dict[str, GSettingsRecord] = {}
        for schema, key in order:
            key_id = f"{schema} {key}"
            rec = entries.get(key_id)
            if rec is None:
                continue
            cur = gsettings_get(schema, key)
            if cur is None:
                log_err(f"Failed to read GSettings key '{key_id}'; leaving it unchanged.")
                remaining[key_id] = rec
                had_error = True
                continue
            if not rec.matches(cur):
                continue
            if not gsettings_set(schema, key, rec.prev):
                remaining[key_id] = rec
                had_error = True

        return remaining, had_error

    # -- Public state transitions --

    def activate(self, endpoint: ProxyEndpoint | None = None) -> int:
        try:
            with self._mutation_lock():
                return self._activate_unlocked(endpoint)
        except OSError as exc:
            log_err(f"Failed to acquire mutation lock {self.paths.lock_file}: {exc}")
            return 1

    def _activate_unlocked(self, endpoint: ProxyEndpoint | None = None) -> int:
        try:
            cfg = self.load_config(strict=True)
        except OSError as exc:
            log_err(f"Refusing to use config file {self.paths.config_file}: {exc}")
            return 1

        should_save_cfg = endpoint is not None
        if endpoint is not None:
            cfg = cfg.with_endpoint(endpoint)

        try:
            target = cfg.resolve_target(self.paths.config_file)
        except ValidationError as exc:
            log_err(str(exc))
            return 1

        try:
            old_state = self.load_state()
        except OSError as exc:
            log_err(f"Refusing to use state file {self.paths.state_file}: {exc}")
            return 1

        if not self._check_env_writable(old_state):
            return 1

        old_gs = old_state.gsettings if old_state is not None else {}
        old_sd = old_state.systemd if old_state is not None else {}
        old_env = old_state.env_file if old_state is not None else None
        new_env_content = target.render_env_file()

        # Phase 1: Preflight & plan all snapshots before mutating any file or live setting.
        sd_plan: _SystemdPlan | None = None
        if shutil.which("systemctl") is not None:
            sd_plan = self._plan_systemd(target, old_sd)
            if sd_plan is None:
                log_err("Aborting activation: unable to read systemd user environment.")
                return 1
        elif old_sd:
            log_warn(
                "Systemd user manager is unavailable; preserving existing systemd recovery records."
            )

        gs_plan: _GSettingsPlan | None = None
        if has_gsettings():
            gs_plan = self._plan_gsettings(target, old_gs)
            if gs_plan is None:
                log_err("Aborting activation: unable to read GNOME proxy settings.")
                return 1
        elif old_gs:
            log_warn(
                "GNOME proxy schema is unavailable; preserving existing GSettings recovery records."
            )

        pre_env = (
            old_env.plan_update(new_env_content)
            if old_env is not None
            else EnvFileRecord(applied_content=new_env_content)
        )
        pre_state = RecoveryState(
            active=True,
            env_file=pre_env,
            systemd=sd_plan.pre_records if sd_plan is not None else dict(old_sd),
            gsettings=gs_plan.pre_records if gs_plan is not None else dict(old_gs),
        )

        # Phase 2: Persist WAL recovery snapshot BEFORE mutating live settings.
        try:
            self.save_state(pre_state)
        except OSError as exc:
            log_err(f"Failed to persist recovery state {self.paths.state_file}: {exc}")
            return 1

        # Phase 3: Apply live changes.
        try:
            atomic_write_regular(
                self.paths.env_file,
                new_env_content,
                allow_existing=(
                    lambda existing: old_state is not None and old_state.can_overwrite_env(existing)
                ),
            )
        except OSError as exc:
            log_err(f"Failed to write environment file {self.paths.env_file}: {exc}")
            try:
                if old_state is None:
                    self.remove_state()
                else:
                    self.save_state(old_state)
            except OSError as state_exc:
                log_err(f"Failed to rollback recovery state {self.paths.state_file}: {state_exc}")
            return 1

        had_error = False
        if should_save_cfg:
            try:
                self.save_config(cfg)
            except OSError as exc:
                log_err(f"Failed to write config file {self.paths.config_file}: {exc}")
                had_error = True

        final_sd: dict[str, SystemdRecord] = dict(old_sd)
        if sd_plan is not None:
            final_sd, sd_err = self._apply_systemd(sd_plan, pre_state.systemd)
            had_error = had_error or sd_err

        final_gs: dict[str, GSettingsRecord] = dict(old_gs)
        if gs_plan is not None:
            final_gs, gs_err = self._apply_gsettings(gs_plan, old_gs)
            had_error = had_error or gs_err

        # Phase 4: Reconcile final recovery state (clearing WAL pending fields).
        final_state = RecoveryState(
            active=True,
            env_file=EnvFileRecord(applied_content=new_env_content),
            systemd=final_sd,
            gsettings=final_gs,
        )
        if final_state != pre_state:
            try:
                if not final_state.has_managed_entries() and old_state is None and had_error:
                    self.remove_state()
                else:
                    self.save_state(final_state)
            except OSError as exc:
                log_err(f"Failed to reconcile recovery state {self.paths.state_file}: {exc}")
                had_error = True

        if had_error:
            log_err(
                "Proxy activation completed with errors; desktop settings may be partially updated."
            )
            return 1

        print(f"Proxy enabled (terminal + systemd GUI + GSettings): {target.endpoint.address}")
        return 0

    def deactivate(self) -> int:
        try:
            with self._mutation_lock():
                return self._deactivate_unlocked()
        except OSError as exc:
            log_err(f"Failed to acquire mutation lock {self.paths.lock_file}: {exc}")
            return 1

    def _deactivate_unlocked(self) -> int:
        try:
            state = self.load_state()
        except UnmanagedPathError as exc:
            log_warn(f"Leaving unmanaged state file untouched ({exc}).")
            return 1
        except OSError as exc:
            log_err(f"Failed to read state file {self.paths.state_file}: {exc}")
            return 1

        if state is None:
            try:
                if self.paths.env_file.is_symlink() or self.paths.env_file.exists():
                    log_warn(f"Leaving unmanaged environment file {self.paths.env_file} untouched.")
            except OSError:
                pass
            print("Proxy disabled (terminal + systemd GUI + GSettings)")
            return 0

        had_error = False
        removed_env = False
        rem_env: EnvFileRecord | None = None

        if state.env_file is not None:
            try:
                existing = read_regular_text(self.paths.env_file)
            except UnmanagedPathError:
                log_warn(f"Leaving unmanaged environment file {self.paths.env_file} untouched.")
            except OSError as exc:
                log_err(f"Failed to inspect environment file {self.paths.env_file}: {exc}")
                rem_env = state.env_file
                had_error = True
            else:
                if existing is not None:
                    if state.env_file.matches(existing):
                        try:
                            self.paths.env_file.unlink()
                            removed_env = True
                        except OSError as exc:
                            log_err(
                                f"Failed to remove environment file {self.paths.env_file}: {exc}"
                            )
                            rem_env = state.env_file
                            had_error = True
                    else:
                        log_warn(
                            f"Leaving modified environment file {self.paths.env_file} untouched."
                        )
        elif self.paths.env_file.is_symlink() or self.paths.env_file.exists():
            log_warn(f"Leaving unmanaged environment file {self.paths.env_file} untouched.")

        rem_sd, sd_err = self._restore_systemd(state.systemd, removed_env)
        had_error = had_error or sd_err

        rem_gs, gs_err = self._restore_gsettings(state.gsettings)
        had_error = had_error or gs_err

        if had_error:
            remaining = RecoveryState(
                active=True,
                env_file=rem_env,
                systemd=rem_sd,
                gsettings=rem_gs,
            )
            try:
                self.save_state(remaining)
            except OSError as exc:
                log_err(f"Failed to update recovery state {self.paths.state_file}: {exc}")
            log_err("Proxy deactivation completed with errors; keeping state for retry.")
            return 1

        try:
            self.remove_state()
        except OSError as exc:
            log_err(f"Failed to remove state file {self.paths.state_file}: {exc}")
            return 1

        print("Proxy disabled (terminal + systemd GUI + GSettings)")
        return 0

    def toggle(self, endpoint: ProxyEndpoint | None = None) -> int:
        try:
            with self._mutation_lock():
                return (
                    self._deactivate_unlocked()
                    if self.is_active()
                    else self._activate_unlocked(endpoint)
                )
        except OSError as exc:
            log_err(f"Failed to acquire mutation lock {self.paths.lock_file}: {exc}")
            return 1

    def set_address(self, endpoint: ProxyEndpoint) -> int:
        try:
            with self._mutation_lock():
                return self._set_address_unlocked(endpoint)
        except OSError as exc:
            log_err(f"Failed to acquire mutation lock {self.paths.lock_file}: {exc}")
            return 1

    def _set_address_unlocked(self, endpoint: ProxyEndpoint) -> int:
        try:
            cfg = self.load_config(strict=True).with_endpoint(endpoint)
            self.save_config(cfg)
        except OSError as exc:
            log_err(f"Failed to write config file {self.paths.config_file}: {exc}")
            return 1
        return 0

    def clear_address(self) -> int:
        try:
            with self._mutation_lock():
                cfg = self.load_config(strict=True).with_endpoint(None)
                self.save_config(cfg)
        except OSError as exc:
            log_err(f"Failed to write config file {self.paths.config_file}: {exc}")
            return 1
        return 0

    def edit_config(self, endpoint: ProxyEndpoint | None = None) -> int:
        try:
            with self._mutation_lock():
                try:
                    assert_not_symlink_or_nonregular(self.paths.config_file)
                except OSError as exc:
                    log_err(f"Refusing to open config file {self.paths.config_file}: {exc}")
                    return 1

                if endpoint is not None:
                    if self._set_address_unlocked(endpoint) != 0:
                        return 1
                elif not self.paths.config_file.exists():
                    try:
                        self.save_config(self.load_config())
                    except OSError as exc:
                        log_err(f"Failed to write config file {self.paths.config_file}: {exc}")
                        return 1
        except OSError as exc:
            log_err(f"Failed to acquire mutation lock {self.paths.lock_file}: {exc}")
            return 1

        if shutil.which("omarchy-launch-editor") is not None:
            proc = run_cmd(["omarchy-launch-editor", str(self.paths.config_file)])
            if proc.returncode != 0:
                log_err(f"Failed to open {self.paths.config_file} with omarchy-launch-editor.")
                return 1
            return 0
        if shutil.which("xdg-open") is not None:
            subprocess.Popen(  # noqa: S603
                ["xdg-open", str(self.paths.config_file)],  # noqa: S607
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return 0
        log_err("No default editor launcher found (omarchy-launch-editor or xdg-open).")
        return 1

    # -- Read-only queries --

    def _active_target(self) -> ProxyTarget | None:
        if not self.is_active():
            return None
        try:
            return self.load_config().resolve_target(self.paths.config_file)
        except ValidationError:
            return None

    def _fetch_ipinfo(
        self,
        timeout: int,
        *,
        use_session_env: bool = False,
    ) -> dict[str, object] | None:
        env = dict(os.environ)
        active = self._active_target()
        if active is not None:
            env.update(active.env_map())
        elif use_session_env:
            for var in PROXY_VARS:
                env.pop(var, None)
            if shutil.which("systemctl") is not None:
                live_sd = read_systemd_env()
                if live_sd is not None:
                    env.update(live_sd)
        args = [
            "curl",
            "-fsS",
            "-m",
            str(timeout),
            "--max-filesize",
            "65536",
            "https://ipinfo.io/json",
        ]
        proc = run_cmd(args, env=env)
        if proc.returncode != 0:
            err = proc.stderr.replace("\n", " ").strip()
            log_err(f"Exit IP lookup failed{f': {err[:160]}' if err else ''}")
            return None
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError:
            log_err("Exit IP response was not valid JSON.")
            return None
        return data if isinstance(data, dict) else None

    def print_state(self) -> int:
        cfg = self.load_config()
        print("on" if self.is_active() else "off")
        print(cfg.endpoint.address if cfg.endpoint is not None else "")
        return 0

    def print_address(self) -> int:
        cfg = self.load_config()
        if cfg.endpoint is not None:
            print(cfg.endpoint.address)
        return 0

    def print_shell_env(self) -> int:
        active = self._active_target()
        if active is None:
            print("off")
            return 0
        print("on")
        values = active.env_map()
        for var in PROXY_VARS:
            print(f"{var}={values[var]}")
        return 0

    def print_ip(self, *, use_session_env: bool = False) -> int:
        data = self._fetch_ipinfo(timeout=5, use_session_env=use_session_env)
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
        print((f"{ip} ({loc})" if loc else ip)[:80])
        return 0

    def print_status(self) -> int:
        cfg = self.load_config()
        print(
            f"Configured target: {cfg.endpoint.address}"
            if cfg.endpoint is not None
            else "Configured target: (empty)"
        )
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

        data = self._fetch_ipinfo(timeout=8)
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


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def _parse_optional_endpoint(cmd: str, args: list[str]) -> ProxyEndpoint | None:
    if len(args) == 0:
        return None
    if len(args) == 2:
        return ProxyEndpoint.parse(args[0], args[1])
    raise ValidationError(f"Usage: {cmd} [host port]")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    cmd = args[0] if args else "status"
    rest = args[1:]
    switch = ProxySwitch(Paths.from_env())

    no_arg_cmds: dict[str, Callable[[], int]] = {
        "off": switch.deactivate,
        "status": switch.print_status,
        "state": switch.print_state,
        "address": switch.print_address,
        "clear-address": switch.clear_address,
        "shell-env": switch.print_shell_env,
    }
    if cmd in no_arg_cmds:
        if rest:
            log_err(f"Unexpected arguments for '{cmd}'.")
            return 1
        return no_arg_cmds[cmd]()

    try:
        if cmd == "ip":
            if not rest:
                return switch.print_ip()
            if rest == ["--session"]:
                return switch.print_ip(use_session_env=True)
            raise ValidationError("Usage: ip [--session]")
        if cmd == "on":
            return switch.activate(_parse_optional_endpoint("on", rest))
        if cmd == "toggle":
            return switch.toggle(_parse_optional_endpoint("toggle", rest))
        if cmd == "edit-config":
            return switch.edit_config(_parse_optional_endpoint("edit-config", rest))
        if cmd == "set-address":
            if len(rest) != 2:
                raise ValidationError("Usage: set-address <host> <port>")
            return switch.set_address(ProxyEndpoint.parse(rest[0], rest[1]))
    except ValidationError as exc:
        log_err(str(exc))
        return 1

    print(
        f"Usage: {sys.argv[0]} {{on [host port]|off|toggle|status|state|address|"
        "set-address <host> <port>|clear-address|edit-config [host port]|ip}",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
