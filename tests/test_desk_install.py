"""install.sh's voice desk reconciliation, against fake systemctl/loginctl/uv/tailscale.

Everything runs against a fixture: a temp HOME, fixture XDG roots, and a copy of
the repo's files (regular files only, so no symlink can lead a write out of it)."""

import os
import json
import shutil
import subprocess
import sys
from threading import Event, Thread
import unittest
from pathlib import Path

from desk_fixtures import install_cert, make_home, wait_until
from desk_phase1 import phase1_root
from llm_switchboard.desk.command_fence import CommandFence, FILE_NAME
from llm_switchboard.desk.config import DeskConfig, PORT_ENV
from llm_switchboard.desk.enrollment import DeskSettings
from llm_switchboard.desk.hub import Hub
from llm_switchboard.desk.operator import HubAbsent, OperatorOp, OperatorServer, operator_request
from llm_switchboard.desk.run_lock import probe
from test_desk_install_drain import ENTRY
from test_desk_qualify import FakeLinux, qualify

REPO = Path(__file__).resolve().parents[1]
INSTALL = REPO / "install.sh"
HUB = "llm-switchboard-desk.service"
ADB = "llm-switchboard-desk-adb.service"
QUALIFY_SERVICE = "llm-switchboard-desk-qualify.service"
QUALIFY_TIMER = "llm-switchboard-desk-qualify.timer"

FAKE_SYSTEMCTL = """#!/bin/bash
echo "$*" >> "$FAKE_DIR/systemctl.log"
shift  # --user
verb=$1; shift
flags=(); units=()
for a in "$@"; do case "$a" in -*) flags+=("$a");; *) units+=("$a");; esac; done
unit=${units[0]:-}
case "$verb" in
  is-active) [ -f "$FAKE_DIR/active/$unit" ] ;;
  is-enabled) [ -f "$FAKE_DIR/enabled/$unit" ] ;;
  enable) touch "$FAKE_DIR/enabled/$unit"; [[ " ${flags[*]} " == *" --now "* ]] && touch "$FAKE_DIR/active/$unit"; true ;;
  disable) rm -f "$FAKE_DIR/enabled/$unit"; [[ " ${flags[*]} " == *" --now "* ]] && rm -f "$FAKE_DIR/active/$unit"; true ;;
  restart) touch "$FAKE_DIR/active/$unit" ;;
  stop) [ -f "$FAKE_DIR/keep-active/$unit" ] || rm -f "$FAKE_DIR/active/$unit" ;;
  show) if [ -f "$FAKE_DIR/active/$unit" ]; then echo activating; else echo inactive; fi ;;
  list-units) if [ -f "$FAKE_DIR/scopes" ]; then cat "$FAKE_DIR/scopes"; fi ;;
  *) true ;;
esac
"""


class DeskInstallTest(unittest.TestCase):
    def setUp(self):
        self.root = make_home(self)
        self.home = self.root / "home"
        self.fake = self.root / "fake"
        bin_dir = self.root / "bin"
        for d in (self.home, bin_dir, self.fake / "active", self.fake / "enabled"):
            d.mkdir(parents=True)
        scripts = {"systemctl": FAKE_SYSTEMCTL, "loginctl": "#!/bin/bash\necho yes\n",
                   "uv": '#!/bin/bash\ntouch "$FAKE_DIR/synced"\n', "tailscale": "#!/bin/bash\necho 100.0.0.1\n"}
        for name, body in scripts.items():
            (bin_dir / name).write_text(body)
            (bin_dir / name).chmod(0o755)
        self.bin_dir = bin_dir
        (bin_dir / "python3").symlink_to(sys.executable)
        xdg = {f"XDG_{name}_HOME": str(self.root / f"xdg-{name.lower()}")
               for name in ("CONFIG", "STATE", "DATA", "CACHE")}
        xdg["XDG_RUNTIME_DIR"] = str(self.root / "xdg-runtime")
        for path in xdg.values():
            Path(path).mkdir()
        self.env = {**os.environ, **xdg, "HOME": str(self.home), "FAKE_DIR": str(self.fake),
                    "PATH": f"{bin_dir}:{os.environ['PATH']}", "USER": "tester",
                    "LLM_SWITCHBOARD_CODEX_SOCKET": ""}
        self.repo = self.root / "repo"
        self.copy_repo_files(self.repo)
        self.local_env = self.repo / "local.env"
        tls = Path(self.env["XDG_CONFIG_HOME"]) / "llm-switchboard/desk/tls"  # where the hub reads it
        tls.mkdir(parents=True)
        (tls / "leaf.pem").write_text("pem")
        (tls / "leaf.key").write_text("key")

    @staticmethod
    def copy_repo_files(dest):
        """Copies tracked and untracked-not-ignored regular files, never following a symlink."""
        listing = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                                 cwd=REPO, capture_output=True, check=True).stdout
        for name in filter(None, listing.decode().split("\0")):
            source = REPO / name
            if source.is_symlink() or not source.is_file():
                continue
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)

    def add_fake_tool(self, name, body):
        (self.bin_dir / name).write_text(body)
        (self.bin_dir / name).chmod(0o755)

    def install(self):
        env = {**self.env, "PYTHONPATH": ""}
        return subprocess.run([str(self.repo / "install.sh")], env=env, capture_output=True,
                              text=True, timeout=30, check=False, cwd=self.repo)

    @property
    def config(self):
        return DeskConfig.from_env(self.env, repo=self.repo)

    def stub_post_install(self):
        cli = self.repo / "bin" / "llm-switchboard"
        actual = cli.with_suffix(".real")
        cli.rename(actual)
        cli.write_text('#!/bin/bash\nif [ "$*" = "desk install-commands" ]; then\n'
                       '  [ -f "$FAKE_DIR/active/llm-switchboard-desk.service" ] || exit 1\n'
                       '  touch "$FAKE_DIR/post-install"\nelse\n'
                       '  exec "$(dirname "$0")/llm-switchboard.real" "$@"\nfi\n')
        cli.chmod(0o755)

    def desk_units(self, *args):
        return subprocess.run([str(self.repo / "scripts" / "desk-units.sh"), str(self.repo), str(self.local_env), *args],
                              env=self.env, capture_output=True, text=True, timeout=60, check=False)

    def calls(self):
        log = self.fake / "systemctl.log"
        return log.read_text().splitlines() if log.exists() else []

    def clear_calls(self):
        (self.fake / "systemctl.log").unlink(missing_ok=True)

    def set_serial(self, serial):
        self.local_env.write_text(f"DESK_ADB_SERIAL={serial}\n")

    def test_first_run_enables_both_units(self):
        self.set_serial("TAB1")
        result = self.desk_units()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"--user enable --now {HUB}", self.calls())
        self.assertIn(f"--user enable --now {ADB}", self.calls())
        self.assertIn("enabled and started", result.stdout)

    def test_rerun_restarts_active_hub_but_leaves_unchanged_adb_alone(self):
        self.set_serial("TAB1")
        self.desk_units()
        self.clear_calls()
        result = self.desk_units()
        self.assertIn(f"--user restart {HUB}", self.calls(), "a rotated leaf needs a hub restart")
        self.assertNotIn(f"--user restart {ADB}", self.calls())
        self.assertIn("restarted", result.stdout)
        self.assertIn("left alone", result.stdout)

    def test_changed_serial_restarts_adb_unit(self):
        self.set_serial("TAB1")
        self.desk_units()
        self.set_serial("TAB2")
        self.clear_calls()
        result = self.desk_units()
        self.assertIn(f"--user restart {ADB}", self.calls())
        self.assertIn("serial, script or unit changed", result.stdout)

    def test_changed_unit_file_restarts_adb_unit(self):
        self.set_serial("TAB1")
        self.desk_units()
        unit = self.home / ".config/systemd/user" / ADB
        unit.write_text(unit.read_text() + "# stale\n")
        self.clear_calls()
        self.desk_units()
        self.assertIn(f"--user restart {ADB}", self.calls())

    def test_emptied_serial_disables_and_stops_adb_unit(self):
        self.set_serial("TAB1")
        self.desk_units()
        self.set_serial("")
        self.clear_calls()
        result = self.desk_units()
        self.assertIn(f"--user disable --now {ADB}", self.calls())
        self.assertFalse((self.fake / "active" / ADB).exists())
        self.assertIn("disabled and stopped", result.stdout)
        # And a further run with no serial and nothing enabled just says how to enable it.
        self.clear_calls()
        again = self.desk_units()
        self.assertNotIn(f"--user disable --now {ADB}", self.calls())
        self.assertIn("Tablet link not enabled", again.stdout)

    def test_missing_leaf_leaves_hub_alone_and_says_why(self):
        (Path(self.env["XDG_CONFIG_HOME"]) / "llm-switchboard/desk/tls/leaf.key").unlink()
        self.set_serial("")
        result = self.desk_units()
        self.assertEqual(result.returncode, 0, result.stderr)
        for verb in ("enable", "disable", "restart"):
            self.assertNotIn(f"--user {verb} --now {HUB}", self.calls())
            self.assertNotIn(f"--user {verb} {HUB}", self.calls())
        self.assertIn("Voice desk hub not enabled", result.stderr)

    def test_install_sh_runs_the_picker_steps_then_the_desk_reconcile(self):
        self.set_serial("TAB1")
        copy = self.repo
        (copy / "local.env").write_text("DESK_ADB_SERIAL=TAB1\n")
        self.stub_post_install()
        result = self.install()
        self.assertTrue((self.fake / "post-install").exists())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = self.calls()
        self.assertIn("--user enable --now llm-switchboard.service", calls)
        self.assertIn("--user restart llm-switchboard.service", calls)
        self.assertIn(f"--user enable --now {HUB}", calls)
        self.assertIn(f"--user enable --now {ADB}", calls)
        self.assertIn("Tablet link: enabled and started", result.stdout)
        self.assertTrue((self.home / ".config/systemd/user/llm-switchboard.service").is_file())

    def test_concurrent_install_refuses_before_drain_or_sync(self):
        self.config.tls_key.unlink()
        self.add_fake_tool("uv", '#!/bin/bash\ntouch "$FAKE_DIR/sync-entered"\n'
                           'while [ ! -e "$FAKE_DIR/sync-release" ]; do sleep 0.02; done\n')
        with subprocess.Popen([str(self.repo / "install.sh")], env=self.env, cwd=self.repo,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as first:
            try:
                wait_until((self.fake / "sync-entered").exists)
                self.assertIsNone(first.poll())
                second = self.install()
                self.assertNotEqual(second.returncode, 0)
                self.assertIn("could not take the install lock", second.stderr)
                self.assertNotIn("install-drain", second.stdout)
                self.assertEqual(self.calls(), [])
            finally:
                (self.fake / "sync-release").touch()
            stdout, stderr = first.communicate(timeout=10)
            self.assertEqual(first.returncode, 0, stdout + stderr)

    def test_downgrade_stops_and_removes_only_qualification_units_with_tls(self):
        result = self.desk_units()
        self.assertEqual(result.returncode, 0, result.stderr)
        unit_dir = self.home / ".config/systemd/user"
        (self.fake / "active" / QUALIFY_SERVICE).touch()
        self.clear_calls()
        result = self.desk_units("--remove-qualification", "--", "true")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls(), [f"--user disable --now {QUALIFY_TIMER}",
                                        f"--user stop {QUALIFY_SERVICE}",
                                        f"--user show --property=ActiveState --value {QUALIFY_TIMER}",
                                        f"--user show --property=ActiveState --value {QUALIFY_SERVICE}",
                                        "--user list-units --type=scope --all --plain --no-legend --no-pager "
                                        "llm-switchboard-qualify-*.scope", "--user daemon-reload"])
        for unit in (QUALIFY_SERVICE, QUALIFY_TIMER):
            self.assertFalse((unit_dir / unit).exists())
            self.assertFalse((self.fake / "active" / unit).exists())
        self.assertTrue((self.fake / "active" / HUB).exists())

    def test_downgrade_excludes_manual_qualification_before_scope_and_through_checkout(self):
        self.assertEqual(self.desk_units().returncode, 0)
        config = self.config
        version = config.claude_versions_dir / "2.1.337"
        version.parent.mkdir(parents=True)
        version.write_text("fixture only")
        version.chmod(0o700)
        link = config.home / ".local/bin/claude"
        link.parent.mkdir(parents=True)
        link.symlink_to(version)
        entered, release = Event(), Event()
        outcomes, reports = [], []

        class BeforeScope(FakeLinux):
            def command(self, *args):
                entered.set()
                if not release.wait(8):
                    raise AssertionError("test did not release manual qualification")
                return super().command(*args)

        runtime = BeforeScope(behavior="no-manager")

        def manual():
            outcomes.append(qualify(config, runtime=runtime, env=self.env, report=reports.append))

        thread = Thread(target=manual)
        thread.start()
        try:
            self.assertTrue(entered.wait(8))
            self.assertFalse(runtime.scopes)
            result = self.desk_units("--remove-qualification", "--", "touch", str(self.fake / "changed"))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("qualification is running", result.stderr)
            self.assertFalse((self.fake / "changed").exists())
        finally:
            release.set()
            thread.join(8)
        self.assertEqual(outcomes, [1], reports)
        self.add_fake_tool("fixture-checkout", '#!/bin/bash\ntouch "$FAKE_DIR/checkout-entered"\n'
                           'while [ ! -e "$FAKE_DIR/checkout-release" ]; do sleep 0.02; done\n'
                           'touch "$FAKE_DIR/changed"\n')
        argv = [str(self.repo / "scripts/desk-units.sh"), str(self.repo), str(self.local_env),
                "--remove-qualification", "--", "fixture-checkout"]
        with subprocess.Popen(argv, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
            try:
                wait_until((self.fake / "checkout-entered").exists)
                rejected = FakeLinux()
                self.assertEqual(qualify(config, runtime=rejected, env=self.env, report=reports.append), 3, reports)
                self.assertFalse(rejected.calls or rejected.scopes)
            finally:
                (self.fake / "checkout-release").touch()
            stdout, stderr = child.communicate(timeout=8)
            self.assertEqual(child.returncode, 0, stdout + stderr)
        self.assertTrue((self.fake / "changed").exists())
        with probe(config.runtime_dir / "qualify.lock"):
            pass

    def test_downgrade_leaves_units_if_qualifier_cannot_be_confirmed_stopped(self):
        self.assertEqual(self.desk_units().returncode, 0)
        (self.fake / "keep-active").mkdir()
        (self.fake / "keep-active" / QUALIFY_SERVICE).touch()
        (self.fake / "active" / QUALIFY_SERVICE).touch()
        self.clear_calls()
        result = self.desk_units("--remove-qualification", "--", "true")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not confirmed inactive", result.stderr)
        self.assertNotIn("--user daemon-reload", self.calls())
        unit_dir = self.home / ".config/systemd/user"
        for unit in (QUALIFY_SERVICE, QUALIFY_TIMER):
            self.assertTrue((unit_dir / unit).exists())

    def test_downgrade_refuses_when_a_transient_qualification_scope_remains(self):
        self.assertEqual(self.desk_units().returncode, 0)
        (self.fake / "scopes").write_text("llm-switchboard-qualify-x0123456.scope loaded active running\n")
        result = self.desk_units("--remove-qualification", "--", "true")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("scope teardown is not confirmed", result.stderr)
        self.assertTrue((self.home / ".config/systemd/user" / QUALIFY_SERVICE).exists())

    def test_fresh_without_tls_installs_picker_and_does_not_check_commands(self):
        self.config.tls_key.unlink()
        self.stub_post_install()
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("fresh install", result.stdout)
        self.assertIn("--user restart llm-switchboard.service", self.calls())
        self.assertFalse((self.fake / "active" / HUB).exists())
        self.assertFalse((self.fake / "post-install").exists())
        self.assertIs(json.loads(self.config.settings_file.read_text())["commands_enabled"], False)

    def test_unproved_drain_stops_before_sync_unit_render_or_mcp_config(self):
        with probe(self.config.hub_run_lock):
            result = self.install()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("held but no desk hub answered", result.stderr)
        self.assertFalse((self.fake / "synced").exists())
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.config.mcp_config.exists())
        self.assertFalse((self.home / ".config/systemd/user").exists())

    def test_foreground_hub_drains_before_tls_and_two_picker_only_reinstalls(self):
        config = self.config
        settings = DeskSettings(config.settings_file)
        settings.set_commands_enabled(True)
        fence = CommandFence(config.config_dir / FILE_NAME)
        fence.reserve(ENTRY)
        config.tls_key.unlink()
        hub = Hub(config)
        hub.refresh_files()
        self.addCleanup(hub.close)

        def handle(message):
            self.assertFalse((self.fake / "synced").exists())
            result = hub.handle_operator(message)
            if message == {"op": "commands", "enabled": False} and result["ok"]:
                self.assertFalse(settings.commands_enabled())
                fence.settle(ENTRY)
            return result

        server = OperatorServer(config.operator_socket, handle)
        self.addCleanup(server.close)
        with probe(config.hub_run_lock):
            server.start()
            result = self.install()
            self.assertIn("command-capable install", result.stdout, result.stderr)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            server.close()
        self.assertFalse((self.fake / "active" / HUB).exists())
        for _ in range(2):
            result = self.install()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("offline empty fence", result.stdout)
            self.assertFalse(settings.commands_enabled())

    def test_pre_command_base_cli_and_foreground_hub_upgrade(self):
        base = phase1_root(self, "e4d4f7a")
        config = self.config
        install_cert(config)
        env = {**self.env, PORT_ENV: "0", "PYTHONPATH": "", "LLM_SWITCHBOARD_TMUX_SOCKET": "desk-test-absent"}
        command = [sys.executable, "-B", "-m", "llm_switchboard", "desk"]
        child = subprocess.Popen([*command, "serve"], env=env, cwd=base, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        try:
            def started():
                try:
                    return operator_request(config.operator_socket, OperatorOp.STATUS)["ok"]
                except HubAbsent:
                    return False

            wait_until(started)
            old = subprocess.run([*command, "status"], env=env, cwd=base, text=True, capture_output=True, timeout=5)
            self.assertEqual(old.returncode, 0, old.stderr)
            self.assertNotIn("commands_enabled", json.loads(old.stdout))
            self.stub_post_install()
            result = self.install()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("pre-command install", result.stdout)
            self.assertFalse(self.config.settings_file.exists())
        finally:
            child.terminate()
            try:
                child.wait(8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(3)

    def test_install_sh_writes_nothing_outside_the_fixture(self):
        sentinel = self.root / "sentinel-config"
        (sentinel / "llm-switchboard/desk").mkdir(parents=True)
        (sentinel / "llm-switchboard/desk/mcp.json").write_text("untouched")
        self.test_install_sh_runs_the_picker_steps_then_the_desk_reconcile()
        mcp = Path(self.env["XDG_CONFIG_HOME"]) / "llm-switchboard/desk/mcp.json"
        self.assertTrue(mcp.is_file(), "install-config must land in the fixture XDG root")
        self.assertIn(str(self.repo), mcp.read_text())
        self.assertNotIn(str(REPO), mcp.read_text())
        self.assertEqual((sentinel / "llm-switchboard/desk/mcp.json").read_text(), "untouched")
        self.assertEqual(sorted(p.name for p in sentinel.rglob("*")), ["desk", "llm-switchboard", "mcp.json"])

    def test_leaf_under_a_non_default_xdg_config_home_keeps_the_hub_running(self):
        # The leaf exists only under XDG_CONFIG_HOME (setUp), never under HOME/.config.
        self.assertFalse((self.home / ".config/llm-switchboard/desk/tls/leaf.pem").exists())
        self.set_serial("")
        self.desk_units()
        self.clear_calls()
        result = self.desk_units()
        self.assertIn(f"--user restart {HUB}", self.calls())
        self.assertNotIn(f"--user disable --now {HUB}", self.calls())
        self.assertNotIn("not enabled", result.stderr)

    def test_without_xdg_config_home_the_leaf_is_found_under_home(self):
        env = {k: v for k, v in self.env.items() if k != "XDG_CONFIG_HOME"}
        tls = self.home / ".config/llm-switchboard/desk/tls"
        tls.mkdir(parents=True)
        (tls / "leaf.pem").write_text("pem")
        (tls / "leaf.key").write_text("key")
        self.set_serial("")
        self.env = env
        result = self.desk_units()
        self.assertIn(f"--user enable --now {HUB}", self.calls())
        self.assertNotIn("not enabled", result.stderr)

    def test_fixture_repo_has_no_symlinks(self):
        self.assertEqual([p for p in self.repo.rglob("*") if p.is_symlink()], [])

    def test_running_hub_is_stopped_when_its_leaf_goes_missing(self):
        self.set_serial("")
        self.desk_units()
        self.assertTrue((self.fake / "active" / HUB).exists())
        (Path(self.env["XDG_CONFIG_HOME"]) / "llm-switchboard/desk/tls/leaf.key").unlink()
        self.clear_calls()
        self.desk_units()
        self.assertIn(f"--user disable --now {HUB}", self.calls())
        self.assertFalse((self.fake / "active" / HUB).exists())

    def test_active_but_disabled_units_are_enabled(self):
        self.set_serial("TAB1")
        self.desk_units()
        for unit in (HUB, ADB):
            (self.fake / "enabled" / unit).unlink()
        self.clear_calls()
        self.desk_units()
        for unit in (HUB, ADB):
            self.assertTrue((self.fake / "enabled" / unit).exists(), unit)

    def test_unchanged_active_disabled_adb_unit_is_still_enabled(self):
        self.set_serial("TAB1")
        self.desk_units()
        (self.fake / "enabled" / ADB).unlink()
        self.clear_calls()
        self.desk_units()
        self.assertNotIn(f"--user restart {ADB}", self.calls())
        self.assertTrue((self.fake / "enabled" / ADB).exists())

    def test_script_content_change_alone_restarts_adb_unit(self):
        self.set_serial("TAB1")
        self.desk_units()
        link = self.repo / "bin" / "desk-adb-link"
        link.write_text(link.read_text() + "# new behavior\n")
        self.clear_calls()
        result = self.desk_units()
        self.assertIn(f"--user restart {ADB}", self.calls())
        self.assertIn("script", result.stdout)

    def test_failed_render_installs_nothing_and_does_not_reload(self):
        self.add_fake_tool("sed", '#!/bin/bash\n'
                           'case "$*" in *@REPO@*) exit 1;; esac\nexec /usr/bin/sed "$@"\n')
        self.set_serial("TAB1")
        result = self.desk_units()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("--user daemon-reload", self.calls())
        installed = self.home / ".config/systemd/user"
        self.assertEqual([p.name for p in installed.glob("llm-switchboard-desk*")], [])

    def test_failed_replacement_is_an_error_not_unchanged(self):
        self.add_fake_tool("mv", "#!/bin/bash\nexit 1\n")
        self.set_serial("TAB1")
        result = self.desk_units()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("--user daemon-reload", self.calls())
        self.assertNotIn("enable", " ".join(self.calls()))


if __name__ == "__main__":
    unittest.main()
