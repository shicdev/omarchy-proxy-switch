"""Comprehensive isolated unit and behavioral tests for proxy.py."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import override

REPO_DIR = Path(__file__).resolve().parent.parent
PROXY_PY = REPO_DIR / "proxy.py"

EXISTING_PROXY_PORT = "3128"
TEST_PROXY_HOST = "127.0.0.1"
TEST_PROXY_PORT = "7890"


class ProxyTestCase(unittest.TestCase):
    @override
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self._restore_permissions)
        self.bin_dir = self.tmp / "bin"
        self.config_home = self.tmp / "config"
        self.state_home = self.tmp / "state"
        self.gs_db = self.tmp / "gsettings.db"
        self.sd_db = self.tmp / "systemd.db"
        self.gs_log = self.tmp / "gsettings.log"
        self.sd_log = self.tmp / "systemctl.log"
        self.dbus_log = self.tmp / "dbus.log"

        for directory in (
            self.bin_dir,
            self.config_home,
            self.state_home,
            self.gs_db,
            self.sd_db,
        ):
            directory.mkdir(parents=True, exist_ok=True)

        self.managed_env = self.config_home / "environment.d" / "90-shicdev-proxy-switch.conf"
        self.user_env = self.config_home / "environment.d" / "10-proxy.conf"
        self.config_file = self.config_home / "proxy-switch" / "env"
        self.state_file = self.state_home / "proxy-switch" / "state.json"

        self._install_mocks()
        self.seed_gsettings()
        self.seed_systemd()

    def _restore_permissions(self) -> None:
        # Restore permissions in case a test chmod'd a directory read-only.
        for path in (self.state_home, self.state_home / "proxy-switch", self.config_home):
            if path.exists():
                path.chmod(0o700)

    def _install_mocks(self) -> None:
        systemctl_script = f"""#!/bin/bash
export PATH="/usr/bin:/bin"
db="{self.sd_db}"
log="{self.sd_log}"
state_file="{self.state_file}"
[[ ${{1:-}} == "--user" ]] && shift
case "${{1:-}}" in
  daemon-reload)
    if [[ -n ${{MOCK_SYSTEMCTL_FAIL_RELOAD:-}} ]]; then
      echo "bus unavailable" >&2
      exit 1
    fi
    printf 'daemon-reload\\n' >>"$log"
    exit 0
    ;;
  show-environment)
    if [[ -n ${{MOCK_SYSTEMCTL_FAIL_SHOW:-}} ]]; then
      echo "bus unavailable" >&2
      exit 1
    fi
    for f in "$db"/*; do
      [[ -f $f ]] || continue
      printf '%s=%s\\n' "$(basename "$f")" "$(cat "$f")"
    done
    exit 0
    ;;
  set-environment)
    shift
    if [[ -n ${{MOCK_REQUIRE_SNAPSHOT_BEFORE_SET:-}} && ! -f $state_file ]]; then
      echo "MOCK_ASSERT_FAIL: state.json missing before set-environment" >&2
      exit 99
    fi
    if [[ -n ${{MOCK_SYSTEMCTL_FAIL_SET:-}} ]]; then
      echo "set-environment failed" >&2
      exit 1
    fi
    for kv in "$@"; do
      k="${{kv%%=*}}"
      v="${{kv#*=}}"
      printf '%s' "$v" >"$db/$k"
    done
    printf 'set-environment %s\\n' "$*" >>"$log"
    exit 0
    ;;
  unset-environment)
    shift
    if [[ -n ${{MOCK_SYSTEMCTL_FAIL_UNSET:-}} ]]; then
      echo "unset-environment failed" >&2
      exit 1
    fi
    for k in "$@"; do
      rm -f "$db/$k"
    done
    printf 'unset-environment %s\\n' "$*" >>"$log"
    exit 0
    ;;
esac
exit 1
"""
        dbus_script = f"""#!/bin/bash
export PATH="/usr/bin:/bin"
if [[ -n ${{MOCK_DBUS_FAIL:-}} ]]; then
  echo "dbus unavailable" >&2
  exit 1
fi
printf '%s\\n' "$*" >>"{self.dbus_log}"
exit 0
"""
        gsettings_script = f"""#!/bin/bash
export PATH="/usr/bin:/bin"
db="{self.gs_db}"
log="{self.gs_log}"
state_file="{self.state_file}"
case "${{1:-}}" in
  list-schemas)
    if [[ -n ${{MOCK_GSETTINGS_NO_SCHEMA:-}} ]]; then
      exit 0
    fi
    echo "org.gnome.system.proxy"
    exit 0
    ;;
  get)
    f="$db/${{2}}__${{3}}"
    [[ -f $f ]] || exit 1
    cat "$f"
    exit 0
    ;;
  set)
    if [[ -n ${{MOCK_REQUIRE_SNAPSHOT_BEFORE_SET:-}} && ! -f $state_file ]]; then
      echo "MOCK_ASSERT_FAIL: state.json missing before gsettings set $2 $3" >&2
      exit 99
    fi
    if [[ -n ${{MOCK_GSETTINGS_DELAY:-}} && "$2 $3" == "org.gnome.system.proxy mode" ]]; then
      sleep "$MOCK_GSETTINGS_DELAY"
    fi
    if [[ -n ${{MOCK_GSETTINGS_FAIL_KEY:-}} && "$2 $3" == "$MOCK_GSETTINGS_FAIL_KEY" ]]; then
      echo "write denied for $2 $3" >&2
      exit 1
    fi
    printf '%s\\n' "$4" >"$db/${{2}}__${{3}}"
    printf '%s\\n' "$*" >>"$log"
    exit 0
    ;;
esac
exit 1
"""
        for name, body in (
            ("systemctl", systemctl_script),
            ("dbus-update-activation-environment", dbus_script),
            ("gsettings", gsettings_script),
        ):
            p = self.bin_dir / name
            p.write_text(body, encoding="utf-8")
            p.chmod(0o755)

    def seed_gsettings(
        self,
        *,
        mode: str = "'none'",
        http_host: str = "''",
        http_port: str = "8080",
        https_host: str = "''",
        https_port: str = "0",
        socks_host: str = "''",
        socks_port: str = "0",
        ignore_hosts: str = "['localhost', '127.0.0.0/8', '::1']",
    ) -> None:
        values = {
            "org.gnome.system.proxy__mode": mode,
            "org.gnome.system.proxy.http__host": http_host,
            "org.gnome.system.proxy.http__port": http_port,
            "org.gnome.system.proxy.https__host": https_host,
            "org.gnome.system.proxy.https__port": https_port,
            "org.gnome.system.proxy.socks__host": socks_host,
            "org.gnome.system.proxy.socks__port": socks_port,
            "org.gnome.system.proxy__ignore-hosts": ignore_hosts,
        }
        for key, value in values.items():
            (self.gs_db / key).write_text(value + "\n", encoding="utf-8")
        self.gs_log.write_text("", encoding="utf-8")

    def seed_systemd(self, env_vars: dict[str, str] | None = None) -> None:
        for item in self.sd_db.iterdir():
            item.unlink()
        for key, value in (env_vars or {}).items():
            (self.sd_db / key).write_text(value, encoding="utf-8")
        self.sd_log.write_text("", encoding="utf-8")
        self.dbus_log.write_text("", encoding="utf-8")

    def gs_value(self, schema: str, key: str) -> str:
        return (self.gs_db / f"{schema}__{key}").read_text(encoding="utf-8").strip()

    def sd_value(self, var: str) -> str | None:
        path = self.sd_db / var
        return path.read_text(encoding="utf-8") if path.exists() else None

    def run_proxy(
        self,
        *args: str,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '')}",
            "HOME": str(self.tmp),
            "XDG_CONFIG_HOME": str(self.config_home),
            "XDG_STATE_HOME": str(self.state_home),
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(PROXY_PY), *args],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )

    def test_validation_rejects_empty_and_malicious_inputs(self) -> None:
        self.assertNotEqual(self.run_proxy("on").returncode, 0)
        for bad_host in (
            "127.0.0.1;id",
            "$(whoami)",
            "<img src=x>",
            "-badhost",
            "a..b",
            "127.0.0.1\n",
            "[::1]\n",
            "[::::]",
            "[fffff::1]",
            "[fe80::1%eth0]",
            "999.999.999.999",
            "1.2.3",
            "foo.-bar",
            "foo-.bar",
            "a" * 64 + ".local",
        ):
            self.assertNotEqual(
                self.run_proxy("on", bad_host, TEST_PROXY_PORT).returncode,
                0,
                f"Expected bad host to fail: {bad_host!r}",
            )

        for bad_port in ("99999", "0", "7890\n", "07890", "-1"):
            self.assertNotEqual(
                self.run_proxy("set-address", TEST_PROXY_HOST, bad_port).returncode,
                0,
                f"Expected bad port to fail: {bad_port!r}",
            )

        # Valid IPv6 literals (including IPv4-mapped) are accepted
        self.assertEqual(self.run_proxy("set-address", "[::1]", TEST_PROXY_PORT).returncode, 0)
        self.assertEqual(
            self.run_proxy("set-address", "[::ffff:127.0.0.1]", TEST_PROXY_PORT).returncode, 0
        )

        # Strict CLI arity: missing or extra arguments are rejected
        for bad_cli in (
            ("on", TEST_PROXY_HOST),
            ("on", TEST_PROXY_HOST, TEST_PROXY_PORT, "extra"),
            ("toggle", TEST_PROXY_HOST),
            ("set-address", TEST_PROXY_HOST),
            ("set-address", TEST_PROXY_HOST, TEST_PROXY_PORT, "extra"),
            ("edit-config", TEST_PROXY_HOST),
            ("off", "extra"),
            ("clear-address", "extra"),
            ("state", "extra"),
        ):
            self.assertNotEqual(
                self.run_proxy(*bad_cli).returncode,
                0,
                f"Expected bad CLI arity to fail: {bad_cli!r}",
            )

        # Unsafe or malformed PROXY_NO_PROXY values are rejected
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        for bad_no_proxy in (
            "localhost;$(id)",
            "localhost,foo bar",
            "localhost,999.0.0.0/99",
            "localhost,-bad",
        ):
            self.config_file.write_text(
                f"PROXY_HOST=127.0.0.1\nPROXY_PORT=7890\nPROXY_NO_PROXY={bad_no_proxy}\n",
                encoding="utf-8",
            )
            res = self.run_proxy("on")
            self.assertNotEqual(res.returncode, 0, f"Expected bad no_proxy to fail: {bad_no_proxy}")
            self.assertFalse(self.state_file.exists())
            self.assertFalse(self.managed_env.exists())

        # Valid PROXY_NO_PROXY with spaces around commas is normalized cleanly
        self.config_file.write_text(
            "PROXY_HOST=127.0.0.1\nPROXY_PORT=7890\n"
            "PROXY_NO_PROXY=localhost, 127.0.0.1 , 192.168.0.0/16, .corp\n",
            encoding="utf-8",
        )
        self.assertEqual(self.run_proxy("on").returncode, 0)
        self.assertEqual(self.sd_value("no_proxy"), "localhost,127.0.0.1,192.168.0.0/16,.corp")
        self.assertIn(
            "no_proxy=localhost,127.0.0.1,192.168.0.0/16,.corp\n",
            self.managed_env.read_text(encoding="utf-8"),
        )
        self.assertEqual(self.run_proxy("off").returncode, 0)

        # Relative XDG paths are ignored per XDG Base Directory Specification
        rel_res = self.run_proxy(
            "set-address",
            TEST_PROXY_HOST,
            TEST_PROXY_PORT,
            extra_env={"XDG_CONFIG_HOME": "relative/config", "XDG_STATE_HOME": "relative/state"},
        )
        self.assertEqual(rel_res.returncode, 0, rel_res.stderr)
        self.assertTrue((self.tmp / ".config" / "proxy-switch" / "env").exists())
        self.assertFalse((REPO_DIR / "relative").exists())

    def test_enable_disable_preserves_user_10_proxy_conf_and_saves_snapshot_first(self) -> None:
        self.user_env.parent.mkdir(parents=True, exist_ok=True)
        user_content = f"# User proxy\nhttp_proxy=http://10.0.0.1:{EXISTING_PROXY_PORT}\n"
        self.user_env.write_text(user_content, encoding="utf-8")

        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        self.config_file.write_text("PROXY_NO_PROXY=localhost,.corp\n", encoding="utf-8")

        res = self.run_proxy(
            "on",
            TEST_PROXY_HOST,
            TEST_PROXY_PORT,
            extra_env={"MOCK_REQUIRE_SNAPSHOT_BEFORE_SET": "1"},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.run_proxy("state").stdout, "on\n127.0.0.1:7890\n")
        self.assertEqual(self.user_env.read_text(encoding="utf-8"), user_content)
        self.assertIn("# Managed by shicdev.proxy-switch\n", self.managed_env.read_text("utf-8"))
        self.assertIn("no_proxy=localhost,.corp\n", self.managed_env.read_text("utf-8"))
        self.assertEqual(self.gs_value("org.gnome.system.proxy", "mode"), "'manual'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "host"), "'127.0.0.1'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "port"), "7890")
        self.assertEqual(
            self.gs_value("org.gnome.system.proxy", "ignore-hosts"),
            "['localhost', '*.corp']",
        )
        self.assertEqual(self.sd_value("http_proxy"), "http://127.0.0.1:7890")
        self.assertEqual(self.sd_value("all_proxy"), "socks5://127.0.0.1:7890")
        self.assertEqual(self.sd_value("no_proxy"), "localhost,.corp")

        off_res = self.run_proxy("off")
        self.assertEqual(off_res.returncode, 0, off_res.stderr)
        self.assertFalse(self.state_file.exists())
        self.assertFalse(self.managed_env.exists())
        self.assertEqual(self.user_env.read_text(encoding="utf-8"), user_content)
        self.assertEqual(self.run_proxy("state").stdout, "off\n127.0.0.1:7890\n")
        self.assertEqual(self.gs_value("org.gnome.system.proxy", "mode"), "'none'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "host"), "''")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "port"), "8080")
        self.assertIsNone(self.sd_value("http_proxy"))
        self.assertIsNone(self.sd_value("all_proxy"))
        self.assertIsNone(self.sd_value("no_proxy"))

    def test_collision_and_symlink_protection(self) -> None:
        self.seed_gsettings(mode="'auto'", http_host="'corp.proxy'", http_port=EXISTING_PROXY_PORT)
        self.seed_systemd({"http_proxy": f"http://corp.proxy:{EXISTING_PROXY_PORT}"})

        # Unmanaged regular file at managed path
        self.managed_env.parent.mkdir(parents=True, exist_ok=True)
        unmanaged = f"# Custom\nhttp_proxy=http://corp.proxy:{EXISTING_PROXY_PORT}\n"
        self.managed_env.write_text(unmanaged, encoding="utf-8")

        res = self.run_proxy("on", TEST_PROXY_HOST, TEST_PROXY_PORT)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ERROR:", res.stderr)
        self.assertFalse(self.state_file.exists())
        self.assertEqual(self.managed_env.read_text(encoding="utf-8"), unmanaged)
        self.assertEqual(self.gs_value("org.gnome.system.proxy", "mode"), "'auto'")
        self.assertEqual(self.sd_value("http_proxy"), f"http://corp.proxy:{EXISTING_PROXY_PORT}")

        off_res = self.run_proxy("off")
        self.assertEqual(off_res.returncode, 0)
        self.assertIn("WARN:", off_res.stderr)
        self.assertEqual(self.managed_env.read_text(encoding="utf-8"), unmanaged)
        self.managed_env.unlink()

        # Symlink at managed path even when target contains marker
        external = self.tmp / "external.conf"
        external.write_text("# Managed by shicdev.proxy-switch\nhttp_proxy=http://v:1\n", "utf-8")
        self.managed_env.symlink_to(external)
        self.assertNotEqual(self.run_proxy("on", TEST_PROXY_HOST, TEST_PROXY_PORT).returncode, 0)
        self.run_proxy("off")
        self.assertTrue(self.managed_env.is_symlink())
        self.assertIn("http://v:1", external.read_text(encoding="utf-8"))
        self.managed_env.unlink()

        # Symlink at config file is refused by set-address
        ext_cfg = self.tmp / "ext-env"
        ext_cfg.write_text("PROXY_HOST=keep\n", encoding="utf-8")
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        self.config_file.unlink(missing_ok=True)
        self.config_file.symlink_to(ext_cfg)
        self.assertNotEqual(
            self.run_proxy("set-address", TEST_PROXY_HOST, TEST_PROXY_PORT).returncode, 0
        )
        self.assertTrue(self.config_file.is_symlink())
        self.assertEqual(ext_cfg.read_text(encoding="utf-8"), "PROXY_HOST=keep\n")

    def test_post_activation_edit_to_env_file_is_preserved(self) -> None:
        self.assertEqual(self.run_proxy("on", TEST_PROXY_HOST, TEST_PROXY_PORT).returncode, 0)
        with self.managed_env.open("a", encoding="utf-8") as handle:
            handle.write("CUSTOM_USER_VAR=keep\n")

        off_res = self.run_proxy("off")
        self.assertEqual(off_res.returncode, 0)
        self.assertIn("WARN:", off_res.stderr)
        self.assertTrue(self.managed_env.exists())
        self.assertIn("CUSTOM_USER_VAR=keep", self.managed_env.read_text(encoding="utf-8"))

        # Subsequent enable refuses to clobber user's modified file
        res = self.run_proxy("on", TEST_PROXY_HOST, TEST_PROXY_PORT)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("CUSTOM_USER_VAR=keep", self.managed_env.read_text(encoding="utf-8"))

    def test_snapshot_save_failure_aborts_before_live_mutations(self) -> None:
        self.seed_gsettings(mode="'auto'", http_host="'keep.me'", http_port=EXISTING_PROXY_PORT)
        self.seed_systemd({"http_proxy": f"http://keep.me:{EXISTING_PROXY_PORT}"})

        state_dir = self.state_file.parent
        state_dir.mkdir(parents=True, exist_ok=True)
        state_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)
        res = self.run_proxy("on", TEST_PROXY_HOST, TEST_PROXY_PORT)
        state_dir.chmod(0o700)

        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ERROR:", res.stderr)
        self.assertFalse(self.managed_env.exists())
        self.assertEqual(self.gs_value("org.gnome.system.proxy", "mode"), "'auto'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "host"), "'keep.me'")
        self.assertEqual(self.sd_value("http_proxy"), f"http://keep.me:{EXISTING_PROXY_PORT}")
        self.assertEqual(self.gs_log.read_text(encoding="utf-8"), "")
        self.assertEqual(self.sd_log.read_text(encoding="utf-8"), "")

    def test_partial_gsettings_write_failure_reports_error_and_rolls_back(self) -> None:
        self.seed_gsettings(mode="'auto'", http_host="'orig.host'", http_port=EXISTING_PROXY_PORT)
        self.seed_systemd({"http_proxy": f"http://orig.host:{EXISTING_PROXY_PORT}"})

        res = self.run_proxy(
            "on",
            TEST_PROXY_HOST,
            TEST_PROXY_PORT,
            extra_env={"MOCK_GSETTINGS_FAIL_KEY": "org.gnome.system.proxy mode"},
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("ERROR:", res.stderr)
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "host"), "'127.0.0.1'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy", "mode"), "'auto'")

        off_res = self.run_proxy("off")
        self.assertEqual(off_res.returncode, 0, off_res.stderr)
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "host"), "'orig.host'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "port"), EXISTING_PROXY_PORT)
        self.assertEqual(self.gs_value("org.gnome.system.proxy", "mode"), "'auto'")
        self.assertEqual(self.sd_value("http_proxy"), f"http://orig.host:{EXISTING_PROXY_PORT}")

    def test_restores_auto_and_manual_and_preserves_post_activation_edits(self) -> None:
        # 1. Restore 'auto' mode and pre-existing systemd vars
        self.seed_gsettings(
            mode="'auto'",
            http_host="'pac.local'",
            http_port=EXISTING_PROXY_PORT,
            https_host="'pac.local'",
            https_port=EXISTING_PROXY_PORT,
            socks_host="'socks.local'",
            socks_port="1080",
            ignore_hosts="['localhost', '*.intranet']",
        )
        self.seed_systemd(
            {
                "http_proxy": f"http://pac.local:{EXISTING_PROXY_PORT}",
                "no_proxy": "localhost,*.intranet",
            }
        )
        self.assertEqual(self.run_proxy("on", TEST_PROXY_HOST, TEST_PROXY_PORT).returncode, 0)
        self.assertEqual(self.run_proxy("off").returncode, 0)
        self.assertEqual(self.gs_value("org.gnome.system.proxy", "mode"), "'auto'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "host"), "'pac.local'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.socks", "port"), "1080")
        self.assertEqual(self.sd_value("http_proxy"), f"http://pac.local:{EXISTING_PROXY_PORT}")
        self.assertEqual(self.sd_value("no_proxy"), "localhost,*.intranet")
        self.assertIsNone(self.sd_value("https_proxy"))

        # 2. Restore pre-existing 'manual' mode without forcing 'none'
        self.seed_gsettings(
            mode="'manual'",
            http_host="'corp.proxy'",
            http_port=EXISTING_PROXY_PORT,
        )
        self.seed_systemd({"http_proxy": f"http://corp.proxy:{EXISTING_PROXY_PORT}"})
        self.assertEqual(self.run_proxy("on", TEST_PROXY_HOST, TEST_PROXY_PORT).returncode, 0)
        self.assertEqual(self.run_proxy("off").returncode, 0)
        self.assertEqual(self.gs_value("org.gnome.system.proxy", "mode"), "'manual'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "host"), "'corp.proxy'")
        self.assertEqual(self.sd_value("http_proxy"), f"http://corp.proxy:{EXISTING_PROXY_PORT}")

        # 3. Preserve post-activation edits in both GSettings and systemd
        self.seed_gsettings(
            mode="'auto'",
            http_host="'old.proxy'",
            http_port=EXISTING_PROXY_PORT,
            https_host="'old.proxy'",
            https_port=EXISTING_PROXY_PORT,
            socks_host="'old.socks'",
            socks_port="1080",
            ignore_hosts="['localhost']",
        )
        self.seed_systemd(
            {
                "http_proxy": f"http://old.proxy:{EXISTING_PROXY_PORT}",
                "https_proxy": f"http://old.proxy:{EXISTING_PROXY_PORT}",
                "all_proxy": "socks5://old.socks:1080",
            }
        )
        self.assertEqual(self.run_proxy("on", TEST_PROXY_HOST, TEST_PROXY_PORT).returncode, 0)

        # Simulate external edits after activation
        (self.gs_db / "org.gnome.system.proxy.http__port").write_text("9999\n", encoding="utf-8")
        (self.gs_db / "org.gnome.system.proxy__mode").write_text("'none'\n", encoding="utf-8")
        (self.gs_db / "org.gnome.system.proxy__ignore-hosts").write_text(
            "['localhost', '*.custom']\n", encoding="utf-8"
        )
        (self.sd_db / "http_proxy").write_text("http://custom.proxy:9999", encoding="utf-8")
        (self.sd_db / "all_proxy").unlink()

        self.assertEqual(self.run_proxy("off").returncode, 0)
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "port"), "9999")
        self.assertEqual(self.gs_value("org.gnome.system.proxy", "mode"), "'none'")
        self.assertEqual(
            self.gs_value("org.gnome.system.proxy", "ignore-hosts"),
            "['localhost', '*.custom']",
        )
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "host"), "'old.proxy'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.socks", "host"), "'old.socks'")
        self.assertEqual(self.sd_value("http_proxy"), "http://custom.proxy:9999")
        self.assertIsNone(self.sd_value("all_proxy"))
        self.assertEqual(self.sd_value("https_proxy"), f"http://old.proxy:{EXISTING_PROXY_PORT}")
        self.assertIsNone(self.sd_value("no_proxy"))

    def test_reenable_preserves_original_baseline_and_inactive_off_is_noop(self) -> None:
        self.seed_gsettings(mode="'auto'", http_host="'orig.proxy'", http_port="8080")
        self.seed_systemd({"http_proxy": "http://orig.proxy:8080"})

        self.assertEqual(self.run_proxy("on", TEST_PROXY_HOST, "7890").returncode, 0)
        self.assertEqual(self.run_proxy("on", TEST_PROXY_HOST, "7891").returncode, 0)
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "port"), "7891")
        self.assertEqual(self.sd_value("http_proxy"), "http://127.0.0.1:7891")

        self.assertEqual(self.run_proxy("off").returncode, 0)
        self.assertEqual(self.gs_value("org.gnome.system.proxy", "mode"), "'auto'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "host"), "'orig.proxy'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "port"), "8080")
        self.assertEqual(self.sd_value("http_proxy"), "http://orig.proxy:8080")
        self.assertIsNone(self.sd_value("https_proxy"))

        # Off when inactive does not touch existing GSettings or systemd
        self.seed_gsettings(mode="'manual'", http_host="'other.tool'", http_port="1080")
        self.seed_systemd({"http_proxy": "http://other.tool:1080"})
        self.assertEqual(self.run_proxy("off").returncode, 0)
        self.assertEqual(self.gs_value("org.gnome.system.proxy", "mode"), "'manual'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "host"), "'other.tool'")
        self.assertEqual(self.sd_value("http_proxy"), "http://other.tool:1080")

    def test_failed_off_keeps_state_for_retry_and_ip_lookup_and_edit_config(self) -> None:
        self.assertEqual(self.run_proxy("on", TEST_PROXY_HOST, TEST_PROXY_PORT).returncode, 0)

        fail_off = self.run_proxy("off", extra_env={"MOCK_SYSTEMCTL_FAIL_UNSET": "1"})
        self.assertNotEqual(fail_off.returncode, 0)
        self.assertIn("ERROR:", fail_off.stderr)
        self.assertTrue(self.state_file.exists())

        retry_off = self.run_proxy("off")
        self.assertEqual(retry_off.returncode, 0, retry_off.stderr)
        self.assertFalse(self.state_file.exists())
        self.assertIsNone(self.sd_value("http_proxy"))

        # Clear address prevents enabling
        self.assertEqual(self.run_proxy("clear-address").returncode, 0)
        self.assertEqual(self.run_proxy("address").stdout, "")
        self.assertNotEqual(self.run_proxy("on").returncode, 0)

        # edit-config creates missing env file and invokes omarchy-launch-editor
        self.config_file.unlink(missing_ok=True)
        opened = self.tmp / "opened_path"
        editor = self.bin_dir / "omarchy-launch-editor"
        editor.write_text(
            f'#!/usr/bin/env bash\nprintf "%s\\n" "$1" > "{opened}"\n',
            encoding="utf-8",
        )
        editor.chmod(0o755)
        self.assertEqual(self.run_proxy("edit-config").returncode, 0)
        self.assertTrue(self.config_file.exists())
        self.assertEqual(opened.read_text(encoding="utf-8").strip(), str(self.config_file))

        # ip lookup parses JSON response safely and strips ANSI/control sequences
        mock_curl = self.bin_dir / "curl"
        payload = json.dumps({"ip": "203.0.113.5", "country": "JP", "city": "\x1b[31mTokyo\r\n"})
        mock_curl.write_text(
            f"#!/usr/bin/env bash\nprintf '%s' '{payload}'\n",
            encoding="utf-8",
        )
        mock_curl.chmod(0o755)
        ip_res = self.run_proxy("ip")
        self.assertEqual(ip_res.returncode, 0, ip_res.stderr)
        self.assertEqual(ip_res.stdout.strip(), "203.0.113.5 (JP Tokyo)")

        # ip --session ignores stale parent process proxy env when inactive
        mock_curl.write_text(
            "#!/bin/bash\n"
            'printf \'{"ip":"%s","country":"DE","city":"Berlin"}\' "${http_proxy:-direct}"\n',
            encoding="utf-8",
        )
        mock_curl.chmod(0o755)
        ip_session_direct = self.run_proxy(
            "ip",
            "--session",
            extra_env={"http_proxy": "http://stale-quickshell:7890"},
        )
        self.assertEqual(ip_session_direct.returncode, 0, ip_session_direct.stderr)
        self.assertEqual(ip_session_direct.stdout.strip(), "direct (DE Berlin)")

        # ip --session respects live systemd user env when present while inactive
        self.seed_systemd({"http_proxy": "http://live-systemd:3128"})
        ip_session_sd = self.run_proxy(
            "ip",
            "--session",
            extra_env={"http_proxy": "http://stale-quickshell:7890"},
        )
        self.assertEqual(ip_session_sd.returncode, 0, ip_session_sd.stderr)
        self.assertEqual(ip_session_sd.stdout.strip(), "http://live-systemd:3128 (DE Berlin)")
        self.seed_systemd()

        # Invalid extra args to ip are still rejected
        self.assertNotEqual(self.run_proxy("ip", "--bogus").returncode, 0)

        # state.json schema check when active
        self.assertEqual(self.run_proxy("on", TEST_PROXY_HOST, TEST_PROXY_PORT).returncode, 0)
        state_data = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(state_data["managed_by"], "shicdev.proxy-switch")
        self.assertEqual(state_data["version"], 1)
        self.assertTrue(state_data["active"])
        self.assertEqual(self.run_proxy("off").returncode, 0)

    def test_preflight_failure_preserves_config_and_skips_dbus_on_systemd_error(self) -> None:
        self.assertEqual(self.run_proxy("set-address", "10.0.0.2", "8080").returncode, 0)
        orig_cfg = self.config_file.read_text(encoding="utf-8")

        # Preflight failure (systemctl show-environment fails) must NOT overwrite saved config
        res = self.run_proxy(
            "on",
            TEST_PROXY_HOST,
            TEST_PROXY_PORT,
            extra_env={"MOCK_SYSTEMCTL_FAIL_SHOW": "1"},
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self.config_file.read_text(encoding="utf-8"), orig_cfg)

        # When systemctl set-environment fails during on, D-Bus sync is skipped
        self.dbus_log.write_text("", encoding="utf-8")
        res_set = self.run_proxy(
            "on",
            TEST_PROXY_HOST,
            TEST_PROXY_PORT,
            extra_env={"MOCK_SYSTEMCTL_FAIL_SET": "1"},
        )
        self.assertNotEqual(res_set.returncode, 0)
        self.assertEqual(self.dbus_log.read_text(encoding="utf-8"), "")
        self.assertEqual(self.run_proxy("off").returncode, 0)

        # edit-config refuses a valid symlink at config_file without launching editor
        ext_target = self.tmp / "secret.txt"
        ext_target.write_text("SECRET=1\n", encoding="utf-8")
        self.config_file.unlink()
        self.config_file.symlink_to(ext_target)
        opened = self.tmp / "should_not_open"
        editor = self.bin_dir / "omarchy-launch-editor"
        editor.write_text(
            f'#!/usr/bin/env bash\nprintf "%s\\n" "$1" > "{opened}"\n',
            encoding="utf-8",
        )
        editor.chmod(0o755)
        self.assertNotEqual(self.run_proxy("edit-config").returncode, 0)
        self.assertFalse(opened.exists())
        self.config_file.unlink()

    def test_wal_crash_recovery_and_missing_tool_retains_snapshot(self) -> None:
        self.seed_gsettings(mode="'auto'", http_host="'orig.proxy'", http_port="8080")
        self.seed_systemd({"http_proxy": "http://orig.proxy:8080"})
        self.assertEqual(self.run_proxy("on", TEST_PROXY_HOST, "7890").returncode, 0)

        # Simulate a crash right after Phase 2 during re-enable (7890 -> 7891):
        # state.json holds applied=7890 + pending=7891 while live settings are split
        state = json.loads(self.state_file.read_text(encoding="utf-8"))
        old_env_content = state["env_file"]["applied_content"]
        state["env_file"]["pending_content"] = old_env_content.replace("7890", "7891")
        state["gsettings"]["org.gnome.system.proxy.http port"]["pending"] = "7891"
        state["systemd"]["http_proxy"]["pending"] = "http://127.0.0.1:7891"
        self.state_file.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        # Live gsettings port moved to 7891, while env_file & systemd stayed at 7890
        (self.gs_db / "org.gnome.system.proxy.http__port").write_text("7891\n", encoding="utf-8")

        # If systemctl & gsettings are temporarily unavailable during off, snapshot MUST be kept
        empty_bin = self.tmp / "empty-bin"
        empty_bin.mkdir()
        off_missing = self.run_proxy("off", extra_env={"PATH": str(empty_bin)})
        self.assertNotEqual(off_missing.returncode, 0)
        self.assertIn("ERROR:", off_missing.stderr)
        self.assertTrue(self.state_file.exists())
        # env_file matched applied_content and was already cleaned up
        self.assertFalse(self.managed_env.exists())

        # Once tools are available again, retry off restores both 7890 and 7891 WAL entries
        off_retry = self.run_proxy("off")
        self.assertEqual(off_retry.returncode, 0, off_retry.stderr)
        self.assertFalse(self.state_file.exists())
        self.assertEqual(self.gs_value("org.gnome.system.proxy", "mode"), "'auto'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "host"), "'orig.proxy'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "port"), "8080")
        self.assertEqual(self.sd_value("http_proxy"), "http://orig.proxy:8080")

    def test_reactivation_with_unavailable_layers_preserves_recovery_records(self) -> None:
        self.seed_gsettings(mode="'auto'", http_host="'orig.proxy'", http_port="8080")
        self.seed_systemd({"http_proxy": "http://orig.proxy:8080", "no_proxy": "localhost,.orig"})

        # Initial activation with all desktop layers available
        self.assertEqual(self.run_proxy("on", TEST_PROXY_HOST, "7890").returncode, 0)
        self.assertEqual(self.gs_value("org.gnome.system.proxy", "mode"), "'manual'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "port"), "7890")
        self.assertEqual(self.sd_value("http_proxy"), "http://127.0.0.1:7890")

        # 1. Reactivate while gsettings schema is temporarily unavailable
        res_no_schema = self.run_proxy(
            "on",
            TEST_PROXY_HOST,
            "7891",
            extra_env={"MOCK_GSETTINGS_NO_SCHEMA": "1"},
        )
        self.assertEqual(res_no_schema.returncode, 0, res_no_schema.stderr)
        self.assertIn("WARN:", res_no_schema.stderr)
        self.assertEqual(self.sd_value("http_proxy"), "http://127.0.0.1:7891")

        # 2. Reactivate while gsettings binary is missing from PATH (only systemctl present)
        sd_only_bin = self.tmp / "sd-only-bin"
        sd_only_bin.mkdir()
        (sd_only_bin / "systemctl").symlink_to(self.bin_dir / "systemctl")
        (sd_only_bin / "dbus-update-activation-environment").symlink_to(
            self.bin_dir / "dbus-update-activation-environment"
        )
        res_no_gs = self.run_proxy(
            "on",
            TEST_PROXY_HOST,
            "7892",
            extra_env={"PATH": str(sd_only_bin)},
        )
        self.assertEqual(res_no_gs.returncode, 0, res_no_gs.stderr)
        self.assertIn("WARN:", res_no_gs.stderr)
        self.assertEqual(self.sd_value("http_proxy"), "http://127.0.0.1:7892")

        # 3. Reactivate while systemctl is missing from PATH (only gsettings present)
        gs_only_bin = self.tmp / "gs-only-bin"
        gs_only_bin.mkdir()
        (gs_only_bin / "gsettings").symlink_to(self.bin_dir / "gsettings")
        res_no_sd = self.run_proxy(
            "on",
            TEST_PROXY_HOST,
            "7893",
            extra_env={"PATH": str(gs_only_bin)},
        )
        self.assertEqual(res_no_sd.returncode, 0, res_no_sd.stderr)
        self.assertIn("WARN:", res_no_sd.stderr)
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "port"), "7893")

        # 4. Once both layers are available again, off restores BOTH original baselines!
        off_res = self.run_proxy("off")
        self.assertEqual(off_res.returncode, 0, off_res.stderr)
        self.assertFalse(self.state_file.exists())
        self.assertEqual(self.gs_value("org.gnome.system.proxy", "mode"), "'auto'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "host"), "'orig.proxy'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "port"), "8080")
        self.assertEqual(self.sd_value("http_proxy"), "http://orig.proxy:8080")
        self.assertEqual(self.sd_value("no_proxy"), "localhost,.orig")
        self.assertIsNone(self.sd_value("https_proxy"))

    def test_snapshot_save_failure_preserves_saved_config(self) -> None:
        self.assertEqual(self.run_proxy("set-address", "10.0.0.9", "8080").returncode, 0)
        orig_cfg = self.config_file.read_text(encoding="utf-8")

        state_dir = self.state_file.parent
        state_dir.mkdir(parents=True, exist_ok=True)
        state_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)
        res = self.run_proxy("on", TEST_PROXY_HOST, TEST_PROXY_PORT)
        state_dir.chmod(0o700)

        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self.config_file.read_text(encoding="utf-8"), orig_cfg)

    def test_overlapping_mutations_are_serialized_by_process_lock(self) -> None:
        self.seed_gsettings(mode="'auto'", http_host="'orig.proxy'", http_port="8080")
        self.seed_systemd({"http_proxy": "http://orig.proxy:8080"})

        env = {
            "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '')}",
            "HOME": str(self.tmp),
            "XDG_CONFIG_HOME": str(self.config_home),
            "XDG_STATE_HOME": str(self.state_home),
            "MOCK_GSETTINGS_DELAY": "0.15",
        }
        with (
            subprocess.Popen(
                [sys.executable, str(PROXY_PY), "on", TEST_PROXY_HOST, "7890"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            ) as p1,
            subprocess.Popen(
                [sys.executable, str(PROXY_PY), "on", TEST_PROXY_HOST, "7891"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            ) as p2,
        ):
            out1, err1 = p1.communicate(timeout=10)
            out2, err2 = p2.communicate(timeout=10)
            self.assertEqual(p1.returncode, 0, err1 or out1)
            self.assertEqual(p2.returncode, 0, err2 or out2)
        self.assertTrue(self.state_file.exists())

        # Overlapping toggle while active must cleanly deactivate and restore baselines
        with subprocess.Popen(
            [sys.executable, str(PROXY_PY), "toggle"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        ) as p_off:
            out_off, err_off = p_off.communicate(timeout=10)
            self.assertEqual(p_off.returncode, 0, err_off or out_off)
        self.assertFalse(self.state_file.exists())
        self.assertFalse(self.managed_env.exists())
        self.assertEqual(self.gs_value("org.gnome.system.proxy", "mode"), "'auto'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "host"), "'orig.proxy'")
        self.assertEqual(self.gs_value("org.gnome.system.proxy.http", "port"), "8080")
        self.assertEqual(self.sd_value("http_proxy"), "http://orig.proxy:8080")

        # Symlink at lock_file is refused cleanly
        lock_file = self.state_file.parent / "lock"
        lock_file.unlink(missing_ok=True)
        lock_file.symlink_to(self.tmp / "ext-lock")
        res_lock = self.run_proxy("on", TEST_PROXY_HOST, "7890")
        self.assertNotEqual(res_lock.returncode, 0)
        self.assertIn("ERROR:", res_lock.stderr)
        lock_file.unlink()


if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

import proxy  # noqa: E402


class ValueObjectAndStateTests(unittest.TestCase):
    def test_value_objects_enforce_invariants_at_construction(self) -> None:
        ep = proxy.ProxyEndpoint.parse("[::1]", "7890")
        self.assertEqual(ep.address, "[::1]:7890")
        self.assertEqual(ep.http_url, "http://[::1]:7890")
        self.assertEqual(ep.socks_url, "socks5://[::1]:7890")
        self.assertEqual(ep.host.gsettings_literal, "'::1'")

        np = proxy.NoProxyList.parse("localhost, 127.0.0.1 , 10.0.0.0/8, .local")
        self.assertEqual(np.env_value, "localhost,127.0.0.1,10.0.0.0/8,.local")
        self.assertEqual(
            np.gsettings_literal,
            "['localhost', '127.0.0.1', '10.0.0.0/8', '*.local']",
        )
        self.assertEqual(proxy.NoProxyList.parse(" , ").gsettings_literal, "@as []")

        with self.assertRaises(proxy.ValidationError):
            proxy.ProxyHost("127.0.0.1\n")
        with self.assertRaises(proxy.ValidationError):
            proxy.ProxyHost("[::::]")
        with self.assertRaises(proxy.ValidationError):
            proxy.ProxyPort.parse("7890\n")
        with self.assertRaises(proxy.ValidationError):
            proxy.ProxyPort(0)
        with self.assertRaises(proxy.ValidationError):
            proxy.ProxyPort(True)
        with self.assertRaises(proxy.ValidationError):
            proxy.NoProxyList.parse("localhost,foo bar")
        with self.assertRaises(proxy.ValidationError):
            proxy.NoProxyList.parse("localhost,999.0.0.0/99")

    def test_recovery_state_roundtrip_and_wal_matching(self) -> None:
        env_v1 = f"{proxy.ENV_MARKER}\nhttp_proxy=http://127.0.0.1:7890\n"
        env_v2 = f"{proxy.ENV_MARKER}\nhttp_proxy=http://127.0.0.1:7891\n"
        env_rec = proxy.EnvFileRecord(env_v1).plan_update(env_v2)
        self.assertTrue(env_rec.matches(env_v1))
        self.assertTrue(env_rec.matches(env_v2))
        self.assertFalse(env_rec.matches("# Other\nhttp_proxy=http://127.0.0.1:7890\n"))

        state = proxy.RecoveryState(
            active=True,
            env_file=env_rec,
            gsettings={
                "org.gnome.system.proxy.http port": proxy.GSettingsRecord(
                    prev="8080", applied="7890", pending="7891"
                )
            },
            systemd={
                "http_proxy": proxy.SystemdRecord(
                    prev_set=True,
                    prev="http://orig:8080",
                    applied="http://127.0.0.1:7890",
                    pending="http://127.0.0.1:7891",
                )
            },
        )
        restored = proxy.RecoveryState.from_json(state.to_json(), Path("state.json"))
        self.assertEqual(restored, state)
        self.assertTrue(restored.gsettings["org.gnome.system.proxy.http port"].matches("7890"))
        self.assertTrue(restored.gsettings["org.gnome.system.proxy.http port"].matches("7891"))
        self.assertFalse(restored.gsettings["org.gnome.system.proxy.http port"].matches("9999"))
        self.assertTrue(restored.systemd["http_proxy"].matches("http://127.0.0.1:7890"))
        self.assertTrue(restored.systemd["http_proxy"].matches("http://127.0.0.1:7891"))
        self.assertFalse(restored.systemd["http_proxy"].matches("http://custom:9999"))


if __name__ == "__main__":
    unittest.main()
