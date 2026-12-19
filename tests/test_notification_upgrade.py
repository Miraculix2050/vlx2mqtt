"""Exercise real upgrade scripts in a temporary tree with fake systemctl/sudo."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class NotificationUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.config = self.base / "config/vlx2mqtt"
        self.data = self.base / "data/vlx2mqtt"
        self.backup = self.base / "backup"
        self.config.mkdir(parents=True)
        self.data.mkdir(parents=True)
        self.config.joinpath("vlx2mqtt.cfg").write_text(
            "[vlx2mqtt]\napi_powercycle_enabled = true\nrecovery_notifications_enabled = true\n"
        )
        self.states = {
            "api_powercycle.json": {"completed_count": 3},
            "recovery_notifications.json": {
                "active": True,
                "outbox": [{"result": "failed", "episode": "test", "path": "external"}],
            },
        }
        for name, value in self.states.items():
            self.data.joinpath(name).write_text(json.dumps(value))
        self.data.joinpath("venv").mkdir()
        self.mockbin = self.base / "mockbin"
        self.mockbin.mkdir()
        stubs = {
            "systemctl": '#!/bin/bash\nif [ "$1" = show ]; then [ "${TEST_QUERY_FAIL:-0}" = 0 ] || exit 1; echo "${TEST_LOAD_STATE:-loaded}"; fi\n',
            "sudo": '#!/bin/bash\necho "$*" >> "$TEST_CALLS"\nif [ "${TEST_STOP_FAIL:-0}" = 1 ]; then exit 1; fi\necho stopped > "$TEST_STOPPED"\n',
            "cp": '#!/bin/bash\ncase "$*" in *api_powercycle.json*|*recovery_notifications.json*) [ -f "$TEST_STOPPED" ] || exit 1; [ "${TEST_COPY_FAIL:-0}" = 0 ] || exit 1;; esac\nexec /usr/bin/cp "$@"\n',
        }
        for name, content in stubs.items():
            p = self.mockbin / name
            p.write_text(content, encoding="utf-8", newline="\n")
            p.chmod(0o755)
        self.env = dict(os.environ)
        self.env.update(
            PATH=str(self.mockbin) + os.pathsep + os.environ.get("PATH", ""),
            LBPCONFIG=str(self.base / "config"),
            LBPDATA=str(self.base / "data"),
            LBPLOG=str(self.base / "logs"),
            TEST_BACKUPROOT=str(self.backup),
            TEST_CALLS=str(self.base / "calls"),
            TEST_STOPPED=str(self.base / "stopped"),
        )
        self.bash = (
            r"C:\Program Files\Git\usr\bin\bash.exe" if os.name == "nt" else shutil.which("bash")
        )

    def run_script(self, name):
        source = (
            (ROOT / name)
            .read_text()
            .replace(
                'LOGBACKUPROOT="${LBPLOG_SAFE}/${PDIR}/.upgrade-backup"',
                'LOGBACKUPROOT="${TEST_BACKUPROOT}"',
            )
            .replace(
                'TMPBACKUPROOT="/tmp/vlx2mqtt-upgrade"',
                'TMPBACKUPROOT="${TEST_BACKUPROOT}-fallback"',
            )
            .replace(
                'LEGACY_BACKUPROOT="/tmp/${PTEMPDIR}_upgrade"',
                'LEGACY_BACKUPROOT="${TEST_BACKUPROOT}-legacy"',
            )
        )
        path = self.base / name
        # Never inherit the host LoxBerry environment or backup locations.
        source = source.replace("/etc/environment", "/dev/null")
        self.assertNotIn('TMPBACKUPROOT="/tmp/', source)
        self.assertNotIn('LEGACY_BACKUPROOT="/tmp/', source)
        self.assertNotIn('LOGBACKUPROOT="${LBPLOG_SAFE}', source)
        self.assertIn('TMPBACKUPROOT="${TEST_', source)
        self.assertIn('LOGBACKUPROOT="${TEST_', source)
        path.write_text(source, encoding="utf-8", newline="\n")
        return subprocess.run(
            [self.bash, str(path), "test-id", "vlx2mqtt", "vlx2mqtt", "test-version"],
            env=self.env,
            capture_output=True,
            text=True,
        )

    def test_state_and_outbox_survive_installer_data_removal(self):
        before = self.run_script("preupgrade.sh")
        self.assertEqual(before.returncode, 0, before.stdout + before.stderr)
        self.assertIn("/bin/systemctl stop vlx2mqtt.service", (self.base / "calls").read_text())
        self.assertFalse((self.backup / "recovery/venv").exists())
        self.assertTrue(self.data.resolve().is_relative_to(self.base))
        shutil.rmtree(self.data)
        self.config.joinpath("vlx2mqtt.cfg").write_text(
            "[vlx2mqtt]\napi_powercycle_enabled = false\n"
        )
        after = self.run_script("postupgrade.sh")
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
        for name, value in self.states.items():
            self.assertEqual(json.loads((self.data / name).read_text()), value)
        self.assertIn(
            "api_powercycle_enabled = true", self.config.joinpath("vlx2mqtt.cfg").read_text()
        )
        self.assertFalse(self.backup.exists())

    def test_failed_service_stop_aborts_before_state_backup(self):
        self.env["TEST_STOP_FAIL"] = "1"
        result = self.run_script("preupgrade.sh")
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.backup / "recovery/api_powercycle.json").exists())

    def test_failed_state_restore_retains_backup(self):
        self.assertEqual(self.run_script("preupgrade.sh").returncode, 0)
        self.env["TEST_COPY_FAIL"] = "1"
        result = self.run_script("postupgrade.sh")
        self.assertEqual(result.returncode, 2)
        self.assertTrue((self.backup / "recovery/api_powercycle.json").exists())

    def test_auto_restart_pending_unit_is_stopped_without_main_pid(self):
        self.env["TEST_PID"] = "0"
        self.assertEqual(self.run_script("preupgrade.sh").returncode, 0)
        self.assertIn("/bin/systemctl stop vlx2mqtt.service", (self.base / "calls").read_text())

    def test_service_query_failure_aborts_upgrade(self):
        self.env["TEST_QUERY_FAIL"] = "1"
        self.assertEqual(self.run_script("preupgrade.sh").returncode, 2)
        self.assertFalse((self.backup / "recovery/api_powercycle.json").exists())

    def test_legacy_handover_restores_state(self):
        self.base.joinpath("stopped").write_text("stopped by legacy preupgrade")
        legacy = Path(str(self.backup) + "-legacy")
        config_backup = legacy / "config/vlx2mqtt"
        config_backup.mkdir(parents=True)
        shutil.copyfile(self.config / "vlx2mqtt.cfg", config_backup / "vlx2mqtt.cfg")
        (legacy / "recovery").mkdir()
        for name, value in self.states.items():
            (legacy / "recovery" / name).write_text(json.dumps(value))
        self.config.joinpath("vlx2mqtt.cfg").write_text(
            "[vlx2mqtt]\napi_powercycle_enabled=false\n"
        )
        result = self.run_script("postupgrade.sh")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(
            "api_powercycle_enabled = true", self.config.joinpath("vlx2mqtt.cfg").read_text()
        )
        for name, value in self.states.items():
            self.assertEqual(json.loads((self.data / name).read_text()), value)
        self.assertFalse(legacy.exists())
