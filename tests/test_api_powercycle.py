import ast
import asyncio
import time
import configparser
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))

from klf_connection import ManagedPyVLX, SessionConnection, RecoveryState, PyVLX, PyVLXException


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.events = []
        self.connects = 0
        self.gateway = ManagedPyVLX(
            host="192.0.2.1",
            password="unused",
            api_powercycle_enabled=True,
            on_recovery=lambda state, detail: self.events.append(state),
            boot_wait=0,
        )
        self.gateway.klf200.reboot = AsyncMock(return_value=True)
        self.gateway.klf200.house_status_monitor_disable = AsyncMock()

        async def connect(gateway):
            self.connects += 1
            gateway.connection.connected = True
            # Exercise re-entry used by actual pyvlx authentication API calls.
            await gateway.ensure_connected()
            await gateway.heartbeat.start()

        self.mock_connect = connect
        self.patcher = patch.object(PyVLX, "connect", connect)
        self.patcher.start()

    async def asyncTearDown(self):
        await self.gateway.aclose()
        self.patcher.stop()

    async def test_initial_connect_never_reboots(self):
        await self.gateway.ensure_connected()
        self.assertEqual(self.connects, 1)
        self.gateway.klf200.reboot.assert_not_awaited()

    async def test_delayed_closed_notification_does_not_mark_new_connection_lost(self):
        await self.gateway.ensure_connected()
        self.gateway._on_connection = Mock()
        await self.gateway._connection_lost()
        self.gateway._on_connection.assert_not_called()
        self.assertIn(
            self.gateway.node_updater.process_frame, self.gateway.connection.frame_received_cbs
        )

    async def test_disabled_reconnect_never_reboots(self):
        self.gateway._api_enabled = False
        await self.gateway.ensure_connected()
        self.gateway.connection.disconnect(notify_callbacks=False)
        await self.gateway.ensure_connected()
        self.assertEqual(self.connects, 2)
        self.gateway.klf200.reboot.assert_not_awaited()

    async def test_reconnect_reboots_once_then_restores_connection(self):
        await self.gateway.ensure_connected()
        self.gateway.connection.disconnect(notify_callbacks=False)
        await self.gateway.ensure_connected()
        self.assertEqual(self.connects, 3)
        self.gateway.klf200.reboot.assert_awaited_once()
        self.assertEqual(self.events, ["rebooting", "waiting", "reconnecting", "completed"])
        await self.gateway.ensure_connected()
        self.assertEqual(self.connects, 3)

    async def test_parallel_callers_wait_for_authentication_not_only_tcp(self):
        entered = asyncio.Event()
        proceed = asyncio.Event()

        async def slow_connect(gateway):
            self.connects += 1
            gateway.connection.connected = True
            entered.set()
            await proceed.wait()
            await gateway.ensure_connected()

        with patch.object(PyVLX, "connect", slow_connect):
            first = asyncio.create_task(self.gateway.ensure_connected())
            await entered.wait()
            second = asyncio.create_task(self.gateway.ensure_connected())
            await asyncio.sleep(0)
            self.assertFalse(second.done())
            proceed.set()
            await asyncio.wait_for(asyncio.gather(first, second), 1)
        self.assertEqual(self.connects, 1)

    async def test_failed_postboot_login_does_not_repeat_reboot(self):
        await self.gateway.ensure_connected()
        self.gateway.connection.disconnect(notify_callbacks=False)

        async def flaky_connect(gateway):
            if self.connects == 2:
                self.connects += 1
                raise PyVLXException("postboot login failed")
            await self.mock_connect(gateway)

        with patch.object(PyVLX, "connect", flaky_connect):
            with self.assertRaises(PyVLXException):
                await self.gateway.ensure_connected()
            await self.gateway.ensure_connected()
        self.gateway.klf200.reboot.assert_awaited_once()
        self.assertEqual(self.events[-1], "completed")

    async def test_uncertain_reboot_is_not_repeated_or_reported_completed(self):
        await self.gateway.ensure_connected()
        self.gateway.connection.disconnect(notify_callbacks=False)
        self.gateway.klf200.reboot.side_effect = PyVLXException("confirmation lost")
        with self.assertRaises(PyVLXException):
            await self.gateway.ensure_connected()
        await self.gateway.ensure_connected()
        self.gateway.klf200.reboot.assert_awaited_once()
        self.assertNotIn("completed", self.events)
        self.assertEqual(self.events[-1], "recovered")

    async def test_failed_connection_cannot_issue_api_reboot(self):
        await self.gateway.ensure_connected()
        self.gateway.connection.disconnect(notify_callbacks=False)
        with patch.object(
            PyVLX, "connect", AsyncMock(side_effect=PyVLXException("connection refused"))
        ):
            with self.assertRaises(PyVLXException):
                await self.gateway.ensure_connected()
        self.gateway.klf200.reboot.assert_not_awaited()

    async def test_external_grace_blocks_connections_and_commands(self):
        self.gateway._connection_allowed = lambda: False
        with self.assertRaisesRegex(PyVLXException, "command not sent"):
            await self.gateway.ensure_connected()
        self.assertEqual(self.connects, 0)

    async def test_external_request_prevents_additional_api_reboot(self):
        await self.gateway.ensure_connected()
        self.gateway.connection.disconnect(notify_callbacks=False)
        self.gateway._recovery_allowed = lambda: False
        await self.gateway.ensure_connected()
        self.assertTrue(self.gateway.get_connected())
        self.gateway.klf200.reboot.assert_not_awaited()

    async def test_external_takeover_cannot_report_old_api_attempt_as_completed(self):
        await self.gateway.ensure_connected()
        self.gateway.connection.disconnect(notify_callbacks=False)
        self.gateway.klf200.reboot.side_effect = PyVLXException("confirmation lost")
        with self.assertRaises(PyVLXException):
            await self.gateway.ensure_connected()
        self.gateway.cancel_pending_api_recovery()
        self.gateway._recovery_allowed = lambda: False
        await self.gateway.ensure_connected()
        self.assertNotIn("completed", self.events)
        self.assertNotIn("recovered", self.events)
        self.gateway.klf200.reboot.assert_awaited_once()

    async def test_expired_external_wait_is_paused_during_api_and_released_after_failure(self):
        requests = []
        ns = {
            "asyncio": SimpleNamespace(
                sleep=AsyncMock(side_effect=[None, asyncio.CancelledError()]),
                CancelledError=asyncio.CancelledError,
            ),
            "logging": logging,
            "time": SimpleNamespace(time=lambda: 100),
            "RECOVERY_WAITING": True,
            "RECOVERY_WAITING_REASON": "klf_disconnected",
            "RECOVERY_WAITING_UNTIL": 0,
            "KLF_STATE": "klf_disconnected",
            "api_recovery_has_priority": lambda: True,
            "request_external_recovery": lambda reason: requests.append(reason),
        }
        bridge_definitions({"recovery_waiting_monitor_task"}, ns)
        await ns["recovery_waiting_monitor_task"]()
        self.assertEqual(requests, [])
        ns["api_recovery_has_priority"] = lambda: False
        ns["asyncio"].sleep = AsyncMock(side_effect=[None, asyncio.CancelledError()])
        await ns["recovery_waiting_monitor_task"]()
        self.assertEqual(requests, ["klf_disconnected"])

    async def test_successful_recovery_clears_pending_external_request(self):
        ns = {
            "KLF_STATE": "klf_connecting",
            "LAST_KLF_ERROR": "old",
            "RECOVERY_REQUESTED": False,
            "RECOVERY_WAITING": True,
            "note_klf_runtime_success": lambda context, token, **kwargs: True,
            "pyvlx": SimpleNamespace(_setup_owner=object()),
            "clear_external_recovery": unittest.mock.Mock(),
            "publish_bridge_status": lambda: None,
        }
        bridge_definitions({"on_klf_connection_state"}, ns)
        ns["on_klf_connection_state"](True, None)
        ns["clear_external_recovery"].assert_called_once_with("KLF connection restored")

    async def test_reconnect_from_heartbeat_does_not_cancel_itself(self):
        await self.gateway.ensure_connected()
        await self.gateway.heartbeat.stop()
        self.gateway.connection.disconnect(notify_callbacks=False)

        async def pulse():
            self.gateway.heartbeat.heartbeat_task = asyncio.current_task()
            await self.gateway.ensure_connected()

        task = asyncio.create_task(pulse())
        await asyncio.wait_for(task, 1)
        self.assertFalse(task.cancelled())
        self.gateway.klf200.reboot.assert_awaited_once()
        self.assertTrue(self.gateway.get_connected())

    async def test_queued_request_is_not_delayed_until_after_reboot(self):
        await self.gateway.ensure_connected()
        self.gateway.connection.disconnect(notify_callbacks=False)
        entered = asyncio.Event()
        proceed = asyncio.Event()

        async def delayed_login(gateway):
            entered.set()
            await proceed.wait()
            await self.mock_connect(gateway)

        with patch.object(PyVLX, "connect", delayed_login):
            owner = asyncio.create_task(self.gateway.ensure_connected())
            await entered.wait()
            queued = asyncio.create_task(self.gateway.ensure_connected())
            await asyncio.sleep(0)
            proceed.set()
            await owner
            with self.assertRaisesRegex(PyVLXException, "command not sent"):
                await queued
        self.gateway.klf200.reboot.assert_awaited_once()

    async def test_shutdown_cancels_boot_wait(self):
        await self.gateway.ensure_connected()
        self.gateway.connection.disconnect(notify_callbacks=False)
        self.gateway._boot_wait = 60
        self.gateway._stop_event.set()
        # Stop during boot rather than refusing setup before it starts.
        self.gateway._stop_event.clear()
        self.gateway._on_recovery = lambda state, detail: (
            self.events.append(state),
            self.gateway._stop_event.set() if state == "waiting" else None,
        )
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(self.gateway.ensure_connected(), 1)
        self.assertIn("interrupted", self.events)
        self.assertFalse(self.gateway.get_connected())

    async def test_commands_during_reboot_are_rejected_without_send(self):
        self.gateway._recovering = True
        with self.assertRaisesRegex(PyVLXException, "command not sent"):
            await self.gateway.ensure_connected()
        self.assertEqual(self.connects, 0)

    async def test_failed_pulses_reset_unresponsive_transport(self):
        await self.gateway.ensure_connected()
        self.gateway._original_pulse = AsyncMock(side_effect=PyVLXException("no reply"))
        with self.assertRaises(PyVLXException):
            await self.gateway._checked_pulse()
        self.assertTrue(self.gateway.get_connected())
        with self.assertRaises(PyVLXException):
            await self.gateway._checked_pulse()
        self.assertFalse(self.gateway.get_connected())

    async def test_cleanup_stops_actual_heartbeat_task(self):
        await self.gateway.ensure_connected()
        task = self.gateway.heartbeat.heartbeat_task
        await self.gateway.aclose(clean=True)
        self.assertTrue(task.done())
        self.assertFalse(self.gateway.get_connected())
        self.gateway.klf200.house_status_monitor_disable.assert_awaited_once()

    async def test_late_heartbeat_success_cannot_report_recovered_connection(self):
        await self.gateway.ensure_connected()
        await self.gateway.heartbeat.stop()
        notifications = Mock()
        self.gateway._on_connection = notifications
        for change in ("disconnected", "transport", "generation", "recovery", "closing"):
            with self.subTest(change=change):
                self.gateway.connection.connected = True
                self.gateway.connection.transport = Mock()
                self.gateway._closing = False
                self.gateway._heartbeat_failures = 1
                entered, finish = asyncio.Event(), asyncio.Event()

                async def pulse():
                    entered.set()
                    await finish.wait()

                self.gateway._original_pulse = pulse
                task = asyncio.create_task(self.gateway._checked_pulse())
                await entered.wait()
                if change == "disconnected":
                    self.gateway.connection.connected = False
                elif change == "transport":
                    self.gateway.connection.transport = Mock()
                elif change == "generation":
                    self.gateway._connection_generation += 1
                elif change == "recovery":
                    self.gateway._recovery_generation += 1
                else:
                    self.gateway._closing = True
                finish.set()
                await task
                notifications.assert_not_called()
                self.assertEqual(self.gateway._heartbeat_failures, 1)

    async def test_late_heartbeat_failure_cannot_close_new_connection(self):
        await self.gateway.ensure_connected()
        await self.gateway.heartbeat.stop()
        self.gateway.connection.transport = Mock()
        notifications = Mock()
        self.gateway._on_connection = notifications
        entered, finish = asyncio.Event(), asyncio.Event()

        async def pulse():
            entered.set()
            await finish.wait()
            raise PyVLXException("old socket timeout")

        self.gateway._original_pulse = pulse
        task = asyncio.create_task(self.gateway._checked_pulse())
        await entered.wait()
        new_transport = Mock()
        self.gateway.connection.transport = new_transport
        self.gateway._connection_generation += 1
        self.gateway._heartbeat_failures = 1
        finish.set()
        with self.assertRaises(PyVLXException):
            await task
        self.assertTrue(self.gateway.connection.connected)
        new_transport.close.assert_not_called()
        self.assertEqual(self.gateway._heartbeat_failures, 1)
        notifications.assert_not_called()

    async def test_current_heartbeat_success_reports_health_and_clears_failures(self):
        await self.gateway.ensure_connected()
        await self.gateway.heartbeat.stop()
        self.gateway._heartbeat_failures = 1
        self.gateway._original_pulse = AsyncMock()
        self.gateway._on_connection = Mock()
        await self.gateway._checked_pulse()
        self.gateway._on_connection.assert_called_once_with(True, None)
        self.assertEqual(self.gateway._heartbeat_failures, 0)

    async def test_transport_loss_during_send_does_not_reconnect_under_semaphore(self):
        with self.assertRaisesRegex(PyVLXException, "command not sent"):
            await self.gateway.send_frame(object())
        self.assertEqual(self.connects, 0)

    async def test_real_pyvlx_setup_with_nested_authentication(self):
        self.patcher.stop()

        async def connect_transport():
            self.connects += 1
            self.gateway.connection.connected = True

        async def gateway_api(**kwargs):
            await self.gateway.ensure_connected()
            return True

        self.gateway.connection.connect = AsyncMock(side_effect=connect_transport)
        for name in (
            "password_enter",
            "get_version",
            "get_protocol_version",
            "house_status_monitor_disable",
            "get_state",
            "set_utc",
            "get_network_setup",
            "house_status_monitor_enable",
        ):
            setattr(self.gateway.klf200, name, AsyncMock(side_effect=gateway_api))
        await asyncio.wait_for(self.gateway.ensure_connected(), 1)
        self.gateway.connection.disconnect(notify_callbacks=False)
        await asyncio.wait_for(self.gateway.ensure_connected(), 1)
        self.assertEqual(self.connects, 3)
        self.gateway.klf200.reboot.assert_awaited_once()
        self.assertEqual(self.events[-1], "completed")

    async def test_numeric_movement_failure_does_not_retry_open(self):
        ns = {
            "logging": logging,
            "asyncio": asyncio,
            "PyVLXException": PyVLXException,
            "CFG": {"root_topic": "test", "verbose": False},
            "scale_to_device": lambda value: value,
            "note_klf_runtime_failure": lambda *args: None,
            "mqtt_publish": lambda *args, **kwargs: None,
        }
        bridge_definitions({"safe_set_position"}, ns)
        device = type("Device", (), {})()
        device.set_position = AsyncMock(side_effect=PyVLXException("command not sent"))
        device.open = AsyncMock()
        device.close = AsyncMock()
        with self.assertLogs(level="ERROR"):
            result = await ns["safe_set_position"](device, 0, "test", {})
        self.assertFalse(result)
        device.open.assert_not_awaited()
        device.close.assert_not_awaited()

    async def test_api_call_queued_on_semaphore_is_rejected_during_and_after_recovery(self):
        from pyvlx.api.api_event import ApiEvent

        class Call(ApiEvent):
            def request_frame(self):
                return object()

        for active in (True, False):
            self.gateway.connection.connected = True
            self.gateway._recovering = False
            write = Mock()
            self.gateway.connection.write = write
            await self.gateway.api_call_semaphore.acquire()
            call = Call(self.gateway)
            task = asyncio.create_task(call.do_api_call())
            await asyncio.sleep(0)
            self.gateway._recovery_generation += 1
            self.gateway._recovering = active
            self.gateway.api_call_semaphore.release()
            with self.assertRaisesRegex(PyVLXException, "command not sent"):
                await task
            write.assert_not_called()
        self.gateway._recovering = False

    async def test_send_rechecks_external_grace_and_allows_setup_owner(self):
        self.gateway.connection.connected = True
        self.gateway.connection.write = Mock()
        await self.gateway.ensure_connected()
        self.gateway._connection_allowed = lambda: False
        with self.assertRaisesRegex(PyVLXException, "command not sent"):
            await self.gateway.send_frame(object())
        self.gateway.connection.write.assert_not_called()
        self.gateway._setup_owner = asyncio.current_task()
        await self.gateway.send_frame(object())
        self.gateway.connection.write.assert_called_once()
        self.gateway._setup_owner = None
        self.gateway._connection_allowed = lambda: True

    async def test_external_takeover_invalidates_command_even_after_grace(self):
        self.gateway.connection.connected = True
        self.gateway.connection.write = Mock()
        await self.gateway.ensure_connected()
        self.gateway.cancel_pending_api_recovery()
        # Grace is already over and the old TCP socket happens to remain open.
        with self.assertRaisesRegex(PyVLXException, "command not sent"):
            await self.gateway.send_frame(object())
        self.gateway.connection.write.assert_not_called()


def bridge_definitions(names, namespace):
    path = Path(__file__).resolve().parents[1] / "bin/vlx2mqtt.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = set(names) | {"external_recovery_grace_active"}
    selected = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in names
        or isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "DEFAULT_CFG" for target in node.targets
        )
    ]
    namespace.setdefault("capture_klf_connection", lambda: None)
    namespace.setdefault("CFG", {})
    namespace.setdefault("publish_shutdown_status", lambda: None)
    namespace.setdefault("SHUTDOWN_REPORT_WRITTEN", False)
    namespace.setdefault("SHUTDOWN_REQUESTED", False)
    namespace.setdefault("BRIDGE_COMMAND_TASKS", set())
    namespace.setdefault("RECOVERY_REQUESTED", False)
    namespace.setdefault("RECONNECT_EVENT", None)
    namespace.setdefault("KLF_SESSION_ACTIVE", False)
    namespace.setdefault("KLF_RECOVERY", RecoveryState())
    namespace.setdefault("WAIT_UNTIL_AFTER_RECOVERY", None)
    namespace.setdefault("time", time)
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(path), "exec"), namespace)


class ConfigAndTelemetryTests(unittest.TestCase):
    def test_external_request_is_deferred_before_api_reboot_starts(self):
        waiting = unittest.mock.Mock()
        ns = {
            "api_recovery_has_priority": lambda: True,
            "logging": logging,
            "set_external_recovery_waiting": waiting,
            "_external_recovery_cooldown_remaining": lambda: 0,
            "RECOVERY_REQUESTED": False,
        }
        bridge_definitions({"request_external_recovery"}, ns)
        ns["request_external_recovery"]("klf_disconnected")
        waiting.assert_called_once_with("klf_disconnected", 0, "API recovery")
        self.assertFalse(ns["RECOVERY_REQUESTED"])

    def test_api_priority_includes_setup_and_allows_external_only_mode(self):
        ns = {
            "CFG": {"api_powercycle_enabled": True},
            "RECOVERY_REQUESTED": False,
            "api_powercycle_active": lambda: False,
            "KLF_RECOVERY": RecoveryState(ever_connected=True),
            "pyvlx": SimpleNamespace(
                _ever_connected=True, _setup_owner=object(), _api_recovery_pending=False
            ),
        }
        bridge_definitions({"api_recovery_has_priority"}, ns)
        self.assertTrue(ns["api_recovery_has_priority"]())
        ns["CFG"]["api_powercycle_enabled"] = False
        self.assertFalse(ns["api_recovery_has_priority"]())
        ns["CFG"]["api_powercycle_enabled"] = True
        ns["RECOVERY_REQUESTED"] = True
        self.assertFalse(ns["api_recovery_has_priority"]())

    def test_rejected_recovery_command_does_not_count_as_external_failure(self):
        ns = {"logging": logging, "api_powercycle_active": lambda: False, "KLF_REFUSED_COUNT": 0}
        bridge_definitions({"note_klf_runtime_failure"}, ns)
        ns["note_klf_runtime_failure"](
            PyVLXException("KLF recovered while request was waiting; command not sent"),
            "command:test:OPEN",
        )
        self.assertEqual(ns["KLF_REFUSED_COUNT"], 0)

    def test_config_requires_explicit_opt_in_and_reads_rain_settings(self):
        ns = {"configparser": configparser, "sys": sys, "re": __import__("re")}
        bridge_definitions(
            {
                "load_cfg_file",
                "_cfg_bool",
                "_cfg_str",
                "_cfg_int",
                "_cfg_float",
                "_valid_topic_name",
            },
            ns,
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.cfg"
            path.write_text("[vlx2mqtt]\n")
            self.assertFalse(ns["load_cfg_file"](str(path))["api_powercycle_enabled"])
            path.write_text(
                "[vlx2mqtt]\napi_powercycle_enabled=true\nrain_skip_during_recovery=false\nrain_read_timeout=9\n"
            )
            cfg = ns["load_cfg_file"](str(path))
            self.assertTrue(cfg["api_powercycle_enabled"])
            self.assertFalse(cfg["rain_skip_during_recovery"])
            self.assertEqual(cfg["rain_read_timeout"], 9)

    def test_mqtt_states_history_and_logs(self):
        publications = []
        with tempfile.TemporaryDirectory() as directory:
            ns = {
                "Any": object,
                "datetime": datetime,
                "timezone": timezone,
                "json": json,
                "os": os,
                "logging": logging,
                "CFG": {"root_topic": "test", "api_powercycle_enabled": True},
                "API_POWERCYCLE_STATE": "idle",
                "API_POWERCYCLE_DETAIL": "",
                "API_POWERCYCLE_HISTORY_PATH": str(Path(directory) / "history.json"),
                "API_POWERCYCLE_HISTORY": {
                    "last_request_at": "none",
                    "last_completed_at": "none",
                    "last_result": "none",
                    "completed_count": 0,
                },
                "mqtt_publish_if_changed": lambda topic, value, **kw: publications.append(
                    (topic, value, kw)
                ),
                "publish_bridge_status": lambda: None,
            }
            bridge_definitions(
                {
                    "api_powercycle_active",
                    "publish_api_powercycle_status",
                    "on_api_powercycle_state",
                },
                ns,
            )
            with self.assertLogs(level="INFO") as logs:
                for state in ["rebooting", "waiting", "reconnecting", "completed"]:
                    ns["on_api_powercycle_state"](state, "test")
            active = [value for topic, value, _ in publications if topic.endswith("/active")]
            self.assertEqual(active, ["true", "true", "true", "false"])
            self.assertTrue(
                all(kwargs == {"qos": 1, "retain": True} for _, _, kwargs in publications)
            )
            saved = json.loads(Path(ns["API_POWERCYCLE_HISTORY_PATH"]).read_text())
            self.assertEqual(saved["completed_count"], 1)
            self.assertEqual(saved["last_result"], "completed")
            self.assertNotEqual(saved["last_completed_at"], "none")
            self.assertEqual(len(logs.output), 4)
            ns["on_api_powercycle_state"]("failed", "no confirmation")
            self.assertEqual(ns["API_POWERCYCLE_HISTORY"]["completed_count"], 1)


class EffectivePublisherTests(unittest.TestCase):
    def test_actual_recovery_publisher_always_republishes_api_status(self):
        api = Mock()
        ns = {
            "publish_api_powercycle_status": api,
            "RECOVERY_REQUESTED": False,
            "RECOVERY_WAITING": False,
            "CFG": {"root_topic": "test", "external_recovery_topic": "test/recovery"},
            "KLF_REFUSED_COUNT": 0,
            "mqtt_publish_if_changed": Mock(),
            "mqtt_publish_state_with_code": Mock(),
            "RECOVERY_REASON_CODE_MAP": {},
            "RECOVERY_STATUS_CODE_MAP": {},
            "logging": logging,
        }
        bridge_definitions({"publish_recovery_status"}, ns)
        ns["publish_recovery_status"]()
        api.assert_called_once()
        tree = ast.parse((Path(__file__).resolve().parents[1] / "bin/vlx2mqtt.py").read_text())
        self.assertEqual(
            sum(
                isinstance(n, ast.FunctionDef) and n.name == "publish_recovery_status"
                for n in tree.body
            ),
            1,
        )
