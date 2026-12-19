"""Shutdown tests use simulated sockets and real PyVLX monitor acknowledgements."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_api_powercycle import bridge_definitions
from klf_connection import ManagedPyVLX, PyVLX, PyVLXException
from shutdown_history import ShutdownHistory
from pyvlx.api.frames import (
    FrameHouseStatusMonitorDisableRequest,
    FrameHouseStatusMonitorDisableConfirmation,
)


class ShutdownGatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.gateway = ManagedPyVLX(host="192.0.2.1", password="unused")
        self.gateway.connection.connected = True
        self.gateway.connection.transport = Mock()
        self.gateway._authenticated = True
        self.gateway.klf200.house_status_monitor_enabled = True
        self.gateway.klf200.reboot = AsyncMock(return_value=True)
        self.reports = []

        def write(frame):
            if isinstance(frame, FrameHouseStatusMonitorDisableRequest):
                self.gateway.connection.frame_received_cb(
                    FrameHouseStatusMonitorDisableConfirmation()
                )

        self.gateway.connection.write = Mock(side_effect=write)

    async def asyncTearDown(self):
        self.gateway.connection.disconnect(notify_callbacks=False)
        if self.gateway.connection.tasks:
            await asyncio.gather(*self.gateway.connection.tasks, return_exceptions=True)

    async def test_real_monitor_request_runs_after_blocking_command_is_cancelled(self):
        entered, released = asyncio.Event(), asyncio.Event()

        async def command():
            await self.gateway.ensure_connected()
            async with self.gateway.api_call_semaphore:
                entered.set()
                try:
                    await asyncio.Future()
                finally:
                    released.set()

        task = asyncio.create_task(command())
        await entered.wait()
        self.gateway._stop_event.set()  # same condition as SIGTERM
        report = await self.gateway.aclose(clean=True, on_shutdown=self.reports.append)
        self.assertTrue(task.cancelled())
        self.assertTrue(released.is_set())
        self.assertEqual(report["monitor"], "confirmed")
        self.assertFalse(self.gateway.klf200.house_status_monitor_enabled)
        self.assertFalse(self.gateway.connection.connected)
        self.gateway.klf200.reboot.assert_not_awaited()

    async def test_admission_is_closed_before_queue_draining(self):
        self.gateway.begin_shutdown()
        with self.assertRaisesRegex(PyVLXException, "command not sent"):
            await self.gateway.ensure_connected()
        self.gateway.connection.write.assert_not_called()

    async def test_opt_in_reboots_once_and_does_not_reconnect(self):
        with patch.object(PyVLX, "connect", AsyncMock()) as connect:
            report = await self.gateway.aclose(
                clean=True, reboot=True, on_shutdown=self.reports.append
            )
            again = await self.gateway.aclose(
                clean=True, reboot=True, on_shutdown=self.reports.append
            )
        self.gateway.klf200.reboot.assert_awaited_once()
        connect.assert_not_awaited()
        self.assertEqual(report, again)
        self.assertEqual(report["result"], "reboot_confirmed")
        self.assertEqual(self.reports[-1]["finished_at"], report["finished_at"])
        self.assertNotEqual(report["boot_wait_until"], "none")

    async def test_unconfirmed_reboot_is_persisted_before_send_and_never_retried(self):
        async def lost_confirmation():
            self.assertEqual(self.reports[-1]["state"], "reboot_requested")
            self.assertNotEqual(self.reports[-1]["boot_wait_until"], "none")
            raise ConnectionResetError("connection closed without confirmation")

        self.gateway.klf200.reboot.side_effect = lost_confirmation
        with self.assertLogs(level="WARNING"):
            report = await self.gateway.aclose(
                clean=True, reboot=True, on_shutdown=self.reports.append
            )
        self.gateway.klf200.reboot.assert_awaited_once()
        self.assertEqual(report["api_reboot"], "unconfirmed")
        self.assertEqual(report["result"], "unconfirmed")

    async def test_monitor_failure_is_retried_but_does_not_prevent_opt_in_reboot(self):
        self.gateway.klf200.house_status_monitor_disable = AsyncMock(
            side_effect=PyVLXException("no confirmation")
        )
        with self.assertLogs(level="WARNING"):
            report = await self.gateway.aclose(clean=True, reboot=True)
        self.assertEqual(self.gateway.klf200.house_status_monitor_disable.await_count, 2)
        self.gateway.klf200.reboot.assert_awaited_once()
        self.assertEqual(report["monitor"], "unconfirmed")
        self.assertEqual(report["api_reboot"], "confirmed")

    async def test_only_tcp_connected_socket_does_not_send_shutdown_api_calls(self):
        self.gateway._authenticated = False
        report = await self.gateway.aclose(clean=True, reboot=True)
        self.gateway.connection.write.assert_not_called()
        self.gateway.klf200.reboot.assert_not_awaited()
        self.assertEqual(report["api_reboot"], "skipped_not_authenticated")

    async def test_disconnected_client_is_never_reopened_for_shutdown(self):
        self.gateway.connection.connected = False
        with patch.object(PyVLX, "connect", AsyncMock()) as connect:
            report = await self.gateway.aclose(clean=True, reboot=True)
        connect.assert_not_awaited()
        self.gateway.klf200.reboot.assert_not_awaited()
        self.assertEqual(report["api_reboot"], "skipped_not_connected")

    async def test_pending_recovery_reboot_is_not_duplicated(self):
        self.gateway._api_recovery_pending = True
        self.gateway._boot_until = asyncio.get_running_loop().time() + 20
        report = await self.gateway.aclose(clean=True, reboot=True)
        self.gateway.klf200.reboot.assert_not_awaited()
        self.assertEqual(report["api_reboot"], "skipped_pending_recovery")
        self.assertNotEqual(report["boot_wait_until"], "none")

    async def test_cancelled_cleanup_closes_transport_and_keeps_cancellation_evidence(self):
        entered = asyncio.Event()

        async def disable(**kwargs):
            entered.set()
            await asyncio.Future()

        self.gateway.klf200.house_status_monitor_disable = disable
        task = asyncio.create_task(
            self.gateway.aclose(clean=True, reboot=True, on_shutdown=self.reports.append)
        )
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.gateway.connection.connected)
        self.gateway.klf200.reboot.assert_not_awaited()
        self.assertEqual(self.reports[-1]["result"], "cancelled")

    async def test_overall_budget_closes_transport_even_when_monitor_never_returns(self):
        timeout = asyncio.timeout

        async def disable(**kwargs):
            await asyncio.Future()

        self.gateway.klf200.house_status_monitor_disable = disable
        with patch.object(
            asyncio, "timeout", lambda seconds: timeout(0.02 if seconds == 15 else seconds)
        ):
            report = await self.gateway.aclose(clean=True, reboot=True)
        self.assertEqual(report["result"], "timeout")
        self.assertFalse(self.gateway.connection.connected)
        self.gateway.klf200.reboot.assert_not_awaited()

    async def test_concurrent_close_callers_share_one_reboot_and_report(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def reboot():
            entered.set()
            await release.wait()
            return True

        self.gateway.klf200.reboot.side_effect = reboot
        first = asyncio.create_task(
            self.gateway.aclose(clean=True, reboot=True, on_shutdown=self.reports.append)
        )
        await entered.wait()
        second = asyncio.create_task(
            self.gateway.aclose(clean=True, reboot=True, on_shutdown=self.reports.append)
        )
        await asyncio.sleep(0)
        release.set()
        a, b = await asyncio.gather(first, second)
        self.assertEqual(a, b)
        self.gateway.klf200.reboot.assert_awaited_once()
        self.assertEqual(self.reports[-1]["result"], "reboot_confirmed")

    async def test_cancel_before_cleanup_child_starts_still_closes_and_records(self):
        task = asyncio.create_task(
            self.gateway.aclose(clean=True, reboot=True, on_shutdown=self.reports.append)
        )
        await asyncio.sleep(0)
        task.cancel()
        with self.assertLogs(level="WARNING"):
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(self.gateway.connection.connected)
        self.assertFalse(self.gateway._authenticated)
        self.assertEqual(self.reports[-1]["result"], "cancelled")
        self.gateway.klf200.reboot.assert_not_awaited()
        again = await self.gateway.aclose(clean=True, reboot=True)
        self.assertEqual(again["result"], "cancelled")

    async def test_boot_wait_starts_after_reboot_acknowledgement(self):
        clock = [100.0]

        async def reboot():
            clock[0] = 105.0
            return True

        self.gateway.klf200.reboot.side_effect = reboot
        with patch("klf_connection.time.time", side_effect=lambda: clock[0]):
            report = await self.gateway.aclose(clean=True, reboot=True)
        requested = datetime.fromisoformat(report["api_reboot_requested_at"]).timestamp()
        deadline = datetime.fromisoformat(report["boot_wait_until"]).timestamp()
        self.assertEqual(requested, 100)
        self.assertEqual(deadline, 135)


class ShutdownHistoryTests(unittest.TestCase):
    def test_persistent_evidence_and_remaining_boot_wait(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "shutdown.json")
            now = datetime.now(timezone.utc)
            report = dict(
                state="reboot_requested",
                api_reboot="unconfirmed",
                boot_wait_until=(now + timedelta(seconds=30)).isoformat(),
            )
            self.assertTrue(ShutdownHistory(path).save(report))
            restored = ShutdownHistory(path)
            self.assertEqual(restored.report, report)
            self.assertEqual(restored.boot_wait_remaining(now + timedelta(seconds=12)), 18)
            self.assertEqual(restored.boot_wait_remaining(now + timedelta(seconds=40)), 0)
            restored.report["boot_wait_until"] = (now + timedelta(days=1)).isoformat()
            self.assertEqual(restored.boot_wait_remaining(now), 30)

    def test_failed_atomic_write_preserves_previous_report(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "shutdown.json")
            history = ShutdownHistory(path)
            self.assertTrue(history.save({"result": "monitor_confirmed"}))
            with (
                patch("shutdown_history.os.replace", side_effect=OSError("disk error")),
                self.assertLogs(level="ERROR"),
            ):
                self.assertFalse(history.save({"result": "pending"}))
            self.assertEqual(ShutdownHistory(path).report["result"], "monitor_confirmed")
            self.assertEqual([p.name for p in Path(directory).iterdir()], ["shutdown.json"])


class ShutdownBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_cleanup_reboots_only_on_regular_stop_and_explicit_opt_in(self):
        for reason, enabled, expected in [
            ("shutdown", False, False),
            ("shutdown", True, True),
            ("session end", True, False),
            ("connect failed", True, False),
        ]:
            with self.subTest(reason=reason, enabled=enabled):
                gateway = SimpleNamespace(aclose=AsyncMock())
                ns = dict(
                    CFG={"shutdown_api_reboot_enabled": enabled}, record_shutdown_report=Mock()
                )
                bridge_definitions({"cleanup_pyvlx_instance"}, ns)
                await ns["cleanup_pyvlx_instance"](gateway, reason)
                self.assertEqual(gateway.aclose.call_args.kwargs["reboot"], expected)
                self.assertIs(
                    gateway.aclose.call_args.kwargs["on_shutdown"],
                    ns["record_shutdown_report"] if reason == "shutdown" else None,
                )

    async def test_late_queued_mqtt_command_is_closed_without_execution(self):
        called = Mock()

        async def command():
            called()

        ns = dict(
            asyncio=asyncio,
            concurrent=__import__("concurrent.futures"),
            logging=logging,
            MAIN_LOOP=asyncio.get_running_loop(),
            CFG={},
            note_klf_runtime_success=Mock(),
            note_klf_runtime_failure=Mock(),
            Optional=object,
        )
        # Runtime annotations require typing.Optional.
        from typing import Optional

        ns["Optional"] = Optional
        bridge_definitions({"submit_coro_from_thread"}, ns)
        future = ns["submit_coro_from_thread"](command(), "open:test")
        ns["SHUTDOWN_REQUESTED"] = True
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wrap_future(future)
        called.assert_not_called()
        self.assertEqual(ns["BRIDGE_COMMAND_TASKS"], set())

    async def test_startup_boot_wait_is_interruptible_and_never_reboots(self):
        event = asyncio.Event()
        ns = dict(
            asyncio=asyncio,
            logging=logging,
            json=json,
            SHUTDOWN_HISTORY=SimpleNamespace(
                report={"api_reboot": "unconfirmed"}, boot_wait_remaining=lambda: 20
            ),
        )
        bridge_definitions({"wait_for_shutdown_reboot"}, ns)
        task = asyncio.create_task(ns["wait_for_shutdown_reboot"](event))
        await asyncio.sleep(0)
        event.set()
        self.assertFalse(await task)

    async def test_shutdown_report_is_persisted_and_published_without_recovery_notice(self):
        with tempfile.TemporaryDirectory() as directory:
            history = ShutdownHistory(str(Path(directory) / "shutdown.json"))
            publications = []
            ns = dict(
                SHUTDOWN_HISTORY=history,
                CFG={"root_topic": "test"},
                mqtt_publish_if_changed=lambda topic, value, **kwargs: publications.append(
                    (topic, value)
                ),
            )
            bridge_definitions({"record_shutdown_report", "publish_shutdown_status"}, ns)
            ns["record_shutdown_report"]({"state": "reboot_requested", "api_reboot": "unconfirmed"})
            self.assertEqual(ShutdownHistory(history.path).report["state"], "reboot_requested")
            self.assertIn(("test/shutdown/api_reboot", "unconfirmed"), publications)

    async def test_stop_during_startup_wait_preserves_deadline_for_next_process(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "shutdown.json")
            history = ShutdownHistory(path)
            deadline = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()
            history.save({"api_reboot": "unconfirmed", "boot_wait_until": deadline})
            ns = dict(
                SHUTDOWN_HISTORY=history,
                SHUTDOWN_REPORT_WRITTEN=False,
                CFG={"shutdown_api_reboot_enabled": True, "root_topic": "test"},
                mqtt_publish_if_changed=Mock(),
                datetime=datetime,
                timezone=timezone,
            )
            bridge_definitions(
                {"cleanup_pyvlx_instance", "record_shutdown_report", "publish_shutdown_status"}, ns
            )
            await ns["cleanup_pyvlx_instance"](None, "shutdown")
            self.assertEqual(ShutdownHistory(path).report["boot_wait_until"], deadline)
            self.assertGreater(ShutdownHistory(path).boot_wait_remaining(), 0)

    async def test_session_reconnect_never_selects_regular_shutdown_reboot(self):
        for regular in (False, True):
            with self.subTest(regular=regular):
                stop, reconnect = asyncio.Event(), asyncio.Event()
                if regular:
                    stop.set()
                else:
                    reconnect.set()

                async def background():
                    await asyncio.Future()

                gateway = SimpleNamespace(begin_shutdown=Mock())
                cleanup = AsyncMock()
                ns = dict(
                    asyncio=asyncio,
                    pyvlx=gateway,
                    logging=logging,
                    connect_pyvlx=AsyncMock(return_value=True),
                    _prune_removed_nodes=Mock(),
                    _register_node_callbacks=Mock(),
                    publish_node_metadata=Mock(),
                    _reset_node_update_timestamps=Mock(),
                    cleanup_pyvlx_instance=cleanup,
                    publish_service_status=Mock(),
                    publish_bridge_status=Mock(),
                )
                for name in (
                    "publish_initial_snapshot",
                    "publish_health_task",
                    "moving_watchdog",
                    "poll_rain_sensors",
                    "status_refresh_task",
                    "preventive_recovery_task",
                    "recovery_clear_monitor_task",
                    "recovery_waiting_monitor_task",
                    "event_stale_monitor_task",
                ):
                    ns[name] = background
                bridge_definitions(
                    {"_run_klf_session", "request_shutdown", "cancel_bridge_commands"}, ns
                )
                result = await ns["_run_klf_session"](stop, reconnect)
                self.assertEqual(result, not regular)
                self.assertEqual(
                    cleanup.call_args.args[1], "shutdown" if regular else "session end"
                )
                self.assertEqual(ns["SHUTDOWN_REQUESTED"], regular)
                gateway.begin_shutdown.assert_called_once()

    async def test_regular_stop_during_initial_setup_reaches_shutdown_cleanup(self):
        gateway = SimpleNamespace(begin_shutdown=Mock())
        cleanup = AsyncMock()

        async def interrupted_setup(stop, reconnect):
            ns["request_shutdown"](stop)
            raise asyncio.CancelledError

        ns = dict(
            asyncio=asyncio,
            signal=__import__("signal"),
            logging=logging,
            CFG={"klf_host": "unused", "mqtt_host": "unused", "mqtt_port": 1883},
            mqttc=Mock(),
            pyvlx=gateway,
            SHUTDOWN_REPORT_WRITTEN=False,
            _run_klf_session=interrupted_setup,
            cleanup_pyvlx_instance=cleanup,
            clear_external_recovery=Mock(),
            get_topic_identifier_mode=lambda: "name",
            publish_service_status=Mock(),
            publish_bridge_status=Mock(),
            LAST_PUBLISH_INFO=None,
            publish_shutdown_status=Mock(),
            wait_for_shutdown_reboot=AsyncMock(return_value=True),
        )
        bridge_definitions({"main", "request_shutdown", "cancel_bridge_commands"}, ns)
        await asyncio.wait_for(ns["main"](), timeout=2)
        cleanup.assert_awaited_once_with(gateway, "shutdown")
