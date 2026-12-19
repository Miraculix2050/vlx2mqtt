"""Outcome notifications tested without contacting LoxBerry or a gateway."""

import asyncio
import json
import logging
import os
from pathlib import Path
import subprocess
import tempfile
import html
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, AsyncMock, patch
from test_api_powercycle import bridge_definitions
from recovery_notifications import RecoveryNotices


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / "history.json")
        self.events = []
        self.notices = self.create()

    def create(self, enabled=True):
        return RecoveryNotices(enabled=enabled, emit=self.events.append, history_path=self.path)

    def test_healthy_startup_and_disabled_option_are_silent(self):
        self.notices.success()
        disabled = self.create(False)
        disabled.stage("api")
        disabled.failure(final=True)
        disabled.success()
        self.assertEqual(self.events, [])

    def test_escalation_emits_only_final_external_success(self):
        self.notices.begin()
        self.notices.stage("api_attempt")
        self.notices.failure(final=False)
        self.notices.stage("external")
        self.assertEqual(self.events, [])
        self.notices.success()
        self.notices.success()
        self.assertEqual([(e["result"], e["path"]) for e in self.events], [("success", "external")])

    def test_each_success_path(self):
        for path in ("reconnect", "api", "api_unconfirmed"):
            self.notices.stage(path)
            self.notices.success()
            self.assertEqual(self.events[-1]["path"], path)

    def test_failure_once_across_restart_then_restoration(self):
        self.notices.stage("external")
        self.notices.failure(final=True)
        restarted = self.create()
        restarted.failure(final=True)
        restarted.success()
        self.assertEqual([e["result"] for e in self.events], ["failed", "success"])
        self.assertEqual(self.events[0]["episode"], self.events[1]["episode"])
        self.assertEqual(self.events[1]["path"], "external")

    def test_observer_error_does_not_break_recovery(self):
        self.notices.emit = Mock(side_effect=RuntimeError("queue unavailable"))
        with self.assertLogs(level="ERROR"):
            self.notices.failure(final=True)
            self.notices.success()
        self.assertFalse(self.notices.state["active"])

    def test_pending_outcomes_survive_failed_delivery_and_restart(self):
        self.notices.stage("api")
        self.notices.failure(final=True)
        failure = self.notices.pending()
        self.notices.success()
        restarted = self.create()
        self.assertEqual(restarted.pending(), failure)
        restarted.acknowledge(failure)
        success = restarted.pending()
        self.assertEqual(success["result"], "success")
        self.assertEqual(success["path"], "api")
        restarted.acknowledge(success)
        self.assertIsNone(self.create().pending())

    def test_disabled_option_holds_persisted_queue(self):
        self.notices.failure(final=True)
        self.assertIsNone(self.create(False).pending())
        self.assertEqual(self.create().pending()["result"], "failed")

    def test_ack_save_failure_retains_pending_outcome(self):
        self.notices.failure(final=True)
        payload = self.notices.pending()
        with patch.object(self.notices, "_save", return_value=False):
            self.notices.acknowledge(payload)
        self.assertEqual(self.notices.pending(), payload)

    def test_perl_helper_calls_public_api_with_outcome_and_severity(self):
        module = Path(self.directory.name) / "LoxBerry/Log.pm"
        module.parent.mkdir()
        module.write_text(
            "package LoxBerry::Log; use JSON; my @rows; sub get_notifications { return @rows; } sub notify_ext { push @rows, {%{$_[0]}}; print JSON->new->utf8->encode($_[0]); } 1;"
        )
        helper = Path(__file__).resolve().parents[1] / "bin/notify_recovery.pl"
        for result, severity, path in [
            ("success", 6, "external"),
            ("failed", 3, "external"),
            ("failed", 3, "api_unconfirmed"),
        ]:
            run = subprocess.run(
                ["perl", "-I" + self.directory.name, str(helper)],
                input=json.dumps({"result": result, "path": path, "episode": "test"}).encode(),
                capture_output=True,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            data = json.loads(run.stdout)
            self.assertEqual(data["PACKAGE"], "vlx2mqtt")
            self.assertEqual(data["SEVERITY"], severity)
            if result == "failed":
                self.assertNotIn("Wiederverbindung nach", data["MESSAGE"])
            if path == "external":
                self.assertIn("nicht bestätigt", data["MESSAGE"])
                self.assertIn("Ausf&#xFC;hrung", data["CONTENTHTML"])
            else:
                self.assertIn("unbestätigter API-Neustartversuch", data["MESSAGE"])
            self.assertTrue(data["CONTENTHTML"].isascii())
            self.assertEqual(html.unescape(data["CONTENTHTML"]), data["MESSAGE"])
        run = subprocess.run(
            ["perl", "-I" + self.directory.name, str(helper)],
            input=b'{"result":"success","path":"invalid"}',
            capture_output=True,
        )
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(run.stdout, b"")

    def test_helper_rejects_silent_database_failure_and_reader_failure(self):
        module = Path(self.directory.name) / "LoxBerry/Log.pm"
        module.parent.mkdir(exist_ok=True)
        helper = Path(__file__).resolve().parents[1] / "bin/notify_recovery.pl"
        payload = json.dumps({"result": "failed", "path": "external", "episode": "test"}).encode()
        for reader in ("return ();", "return undef;"):
            module.write_text(
                "package LoxBerry::Log; sub get_notifications { "
                + reader
                + " } sub notify_ext { return undef; } 1;"
            )
            run = subprocess.run(
                ["perl", "-I" + self.directory.name, str(helper)],
                input=payload,
                capture_output=True,
            )
            self.assertNotEqual(run.returncode, 0)

    def test_helper_deduplicates_result_after_uncertain_submission(self):
        module = Path(self.directory.name) / "LoxBerry/Log.pm"
        module.parent.mkdir(exist_ok=True)
        module.write_text(
            "package LoxBerry::Log; sub get_notifications { return {recovery_episode=>'test', recovery_result=>'failed'}; } sub notify_ext { die 'duplicate'; } 1;"
        )
        helper = Path(__file__).resolve().parents[1] / "bin/notify_recovery.pl"
        run = subprocess.run(
            ["perl", "-I" + self.directory.name, str(helper)],
            input=json.dumps({"result": "failed", "path": "external", "episode": "test"}).encode(),
            capture_output=True,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout, b"")


class FailureGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_waits_for_enabled_chain_and_existing_threshold(self):
        notices = Mock()
        ns = {
            "api_powercycle_active": lambda: False,
            "pyvlx": SimpleNamespace(_api_recovery_pending=False, _boot_until=0),
            "asyncio": asyncio,
            "CFG": {"external_recovery_enabled": False, "external_recovery_threshold": 3},
            "KLF_REFUSED_COUNT": 2,
            "RECOVERY_REQUESTED": False,
            "external_recovery_grace_active": lambda: False,
            "RECOVERY_NOTICES": notices,
        }
        bridge_definitions({"record_recovery_failure"}, ns)
        ns["record_recovery_failure"]()
        notices.failure.assert_called_with(final=False)
        ns["KLF_REFUSED_COUNT"] = 3
        ns["record_recovery_failure"]()
        notices.failure.assert_called_with(final=True)
        ns["CFG"]["external_recovery_enabled"] = True
        ns["record_recovery_failure"]()
        notices.failure.assert_called_with(final=False)
        ns["RECOVERY_REQUESTED"] = True
        ns["external_recovery_grace_active"] = lambda: True
        ns["record_recovery_failure"]()
        notices.failure.assert_called_with(final=False)
        ns["external_recovery_grace_active"] = lambda: False
        ns["record_recovery_failure"]()
        notices.failure.assert_called_with(final=True)
        notices.reset_mock()
        ns["api_powercycle_active"] = lambda: True
        ns["record_recovery_failure"]()
        notices.failure.assert_not_called()
        ns["api_powercycle_active"] = lambda: False
        ns["KLF_RECOVERY"].api_recovery_pending = True
        ns["KLF_RECOVERY"].boot_until = asyncio.get_running_loop().time() + 30
        ns["record_recovery_failure"]()
        notices.failure.assert_not_called()


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def namespace(self):
        ns = {
            "asyncio": asyncio,
            "os": os,
            "json": json,
            "logging": logging,
            "__file__": str(Path(__file__).resolve().parents[1] / "bin/vlx2mqtt.py"),
        }
        bridge_definitions({"deliver_recovery_notification"}, ns)
        return ns

    async def test_helper_receives_json_without_a_shell(self):
        process = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"", b"")))
        payload = {"result": "success", "path": "api", "episode": "test"}
        with patch.object(
            asyncio, "create_subprocess_exec", AsyncMock(return_value=process)
        ) as spawn:
            self.assertTrue(await self.namespace()["deliver_recovery_notification"](payload))
        self.assertEqual(spawn.call_args.args[:2], ("perl", "-I/opt/loxberry/libs/perllib"))
        self.assertTrue(spawn.call_args.args[2].endswith("notify_recovery.pl"))
        self.assertEqual(json.loads(process.communicate.call_args.args[0]), payload)

    async def test_timeout_kills_helper_and_does_not_escape(self):
        process = SimpleNamespace(
            returncode=None,
            communicate=AsyncMock(side_effect=TimeoutError()),
            kill=Mock(),
            wait=AsyncMock(),
        )
        with patch.object(asyncio, "create_subprocess_exec", AsyncMock(return_value=process)):
            with self.assertLogs(level="WARNING"):
                self.assertFalse(
                    await self.namespace()["deliver_recovery_notification"](
                        {"result": "failed", "path": "external"}
                    )
                )
        process.kill.assert_called_once()
        process.wait.assert_awaited_once()

    async def test_worker_keeps_failed_outcome_then_acknowledges_success(self):
        wake = asyncio.Event()
        payload = {"result": "failed", "path": "external"}
        notices = Mock()
        notices.pending.return_value = payload
        deliver = AsyncMock(side_effect=[False, True])
        ns = {
            "asyncio": asyncio,
            "NOTIFICATION_WAKE": wake,
            "RECOVERY_NOTICES": notices,
            "deliver_recovery_notification": deliver,
        }
        bridge_definitions({"recovery_notification_worker"}, ns)
        task = asyncio.create_task(ns["recovery_notification_worker"]())
        try:
            await asyncio.sleep(0)
            notices.acknowledge.assert_not_called()
            notices.acknowledge.side_effect = lambda _: setattr(
                notices.pending, "return_value", None
            )
            wake.set()
            for _ in range(10):
                await asyncio.sleep(0)
                if notices.acknowledge.called:
                    break
            notices.acknowledge.assert_called_once_with(payload)
            self.assertEqual(deliver.await_count, 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
