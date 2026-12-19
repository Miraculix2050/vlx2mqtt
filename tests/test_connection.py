import asyncio
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
from klf_connection import ManagedPyVLX, SessionConnection, PyVLX, PyVLXException


class SessionConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.connection = SessionConnection(SimpleNamespace(host="192.0.2.1", port=51200))
        self.protocols = []
        self.transports = []
        self.closed = AsyncMock()
        self.connection.register_connection_closed_cb(self.closed)

        async def create(factory, **kwargs):
            protocol, transport = factory(), Mock()
            self.protocols.append(protocol)
            self.transports.append(transport)
            return transport, protocol

        self.patcher = patch.object(asyncio.get_running_loop(), "create_connection", create)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    async def asyncTearDown(self):
        self.connection.disconnect(notify_callbacks=False)
        if self.connection.tasks:
            await asyncio.gather(*self.connection.tasks)

    async def test_old_protocol_close_preserves_new_transport(self):
        await self.connection.connect()
        old = self.protocols[-1]
        self.connection.disconnect(notify_callbacks=False)
        await self.connection.connect()
        new = self.transports[-1]
        old.connection_lost(None)
        await asyncio.sleep(0)
        self.assertTrue(self.connection.connected)
        self.assertIs(self.connection.transport, new)
        new.close.assert_not_called()
        self.closed.assert_not_awaited()

    async def test_current_protocol_close_closes_once_and_notifies(self):
        await self.connection.connect()
        self.protocols[-1].connection_lost(None)
        self.protocols[-1].connection_lost(None)
        await asyncio.sleep(0)
        self.assertFalse(self.connection.connected)
        self.transports[-1].close.assert_called_once()
        self.closed.assert_awaited_once()

    async def test_late_close_after_explicit_disconnect_is_silent(self):
        await self.connection.connect()
        self.connection.disconnect(notify_callbacks=False)
        self.protocols[-1].connection_lost(None)
        await asyncio.sleep(0)
        self.closed.assert_not_awaited()

    async def test_failed_setup_retires_its_protocol_callback(self):
        async def fail(factory, **kwargs):
            self.protocols.append(factory())
            raise OSError("setup failed")

        with patch.object(asyncio.get_running_loop(), "create_connection", fail):
            with self.assertRaises(PyVLXException):
                await self.connection.connect()
        failed = self.protocols[-1]
        await self.connection.connect()
        failed.connection_lost(None)
        self.assertTrue(self.connection.connected)
        self.transports[-1].close.assert_not_called()

    async def test_cancelled_setup_retires_its_protocol_callback(self):
        entered = asyncio.Event()

        async def pending(factory, **kwargs):
            self.protocols.append(factory())
            entered.set()
            await asyncio.Future()

        with patch.object(asyncio.get_running_loop(), "create_connection", pending):
            task = asyncio.create_task(self.connection.connect())
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        cancelled = self.protocols[-1]
        await self.connection.connect()
        cancelled.connection_lost(None)
        self.assertTrue(self.connection.connected)
        self.transports[-1].close.assert_not_called()


class ManagedTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.gateway = ManagedPyVLX(host="192.0.2.1", password="unused")
        self.calls = 0

        async def connect(gateway):
            self.calls += 1
            gateway.connection.connected = True
            gateway.connection.transport = Mock()
            await gateway.ensure_connected()

        self.patcher = patch.object(PyVLX, "connect", connect)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    async def asyncTearDown(self):
        await self.gateway.aclose()

    async def test_parallel_setup_uses_one_connection(self):
        await asyncio.gather(self.gateway.ensure_connected(), self.gateway.ensure_connected())
        self.assertEqual(self.calls, 1)

    async def test_shutdown_disables_monitor_and_never_uses_pyvlx_disconnect(self):
        await self.gateway.ensure_connected()
        self.gateway.klf200.house_status_monitor_disable = AsyncMock()
        self.gateway.klf200.reboot = AsyncMock()
        await self.gateway.aclose(clean=True)
        self.gateway.klf200.house_status_monitor_disable.assert_awaited_once()
        self.gateway.klf200.reboot.assert_not_awaited()
        self.assertFalse(self.gateway.connection.connected)

    async def test_cancel_before_child_starts_closes_socket(self):
        await self.gateway.ensure_connected()
        self.gateway._api_tasks.discard(asyncio.current_task())
        task = asyncio.create_task(self.gateway.aclose(clean=True))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.gateway.connection.connected)

    async def test_shutdown_rejects_new_api_call(self):
        self.gateway.begin_shutdown()
        with self.assertRaisesRegex(PyVLXException, "command not sent"):
            await self.gateway.ensure_connected()

    async def test_queued_send_rejected_after_generation_change(self):
        await self.gateway.ensure_connected()
        self.gateway.connection.write = Mock()
        self.gateway.invalidate_queued_commands()
        with self.assertRaisesRegex(PyVLXException, "command not sent"):
            await self.gateway.send_frame(Mock())
        self.gateway.connection.write.assert_not_called()


class RetiringSessionTests(unittest.TestCase):
    def test_reconnect_pending_cannot_reset_current_socket_health(self):
        import ast

        source = (Path(__file__).resolve().parents[1] / "bin/vlx2mqtt.py").read_text(
            encoding="utf-8"
        )
        tree = ast.parse(source)
        definitions = [
            n
            for n in tree.body
            if isinstance(n, ast.FunctionDef)
            and n.name
            in ("capture_klf_connection", "klf_connection_is_current", "note_klf_runtime_success")
        ]
        gateway = SimpleNamespace(
            connection=SimpleNamespace(connected=True, transport=object()),
            _connection_generation=1,
            _recovery_generation=0,
            _closing=False,
            _recovering=False,
        )
        reconnect = asyncio.Event()
        reconnect.set()
        ns = dict(
            api_powercycle_active=lambda: False,
            pyvlx=gateway,
            RECONNECT_EVENT=reconnect,
            KLF_STATE="klf_disconnected",
            KLF_REFUSED_COUNT=4,
            RECOVERY_WAITING=True,
            LAST_KLF_ERROR="failure",
        )
        exec(compile(ast.Module(body=definitions, type_ignores=[]), "bridge", "exec"), ns)
        token = ns["capture_klf_connection"]()
        self.assertTrue(ns["klf_connection_is_current"](token))
        ns["note_klf_runtime_success"]("late command", token)
        self.assertEqual(ns["KLF_STATE"], "klf_disconnected")
        self.assertEqual(ns["KLF_REFUSED_COUNT"], 4)
        self.assertTrue(ns["RECOVERY_WAITING"])
        self.assertEqual(ns["LAST_KLF_ERROR"], "failure")


class SessionHealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_active_sessions_accept_reconnect_requests(self):
        ns = self.bridge_functions()
        ns["request_klf_reconnect"]("during setup")
        self.assertFalse(ns["RECONNECT_EVENT"].is_set())
        ns["KLF_SESSION_ACTIVE"] = True
        ns["request_klf_reconnect"]("session lost")
        self.assertTrue(ns["RECONNECT_EVENT"].is_set())

    async def test_status_reply_reports_success_and_position_change(self):
        import threading
        import time

        ns = self.bridge_functions()
        node = object()
        token = object()
        ns.update(
            CFG={"status_refresh_interval": 1},
            KLF_STATE="klf_connected",
            pyvlx=SimpleNamespace(nodes=[node]),
            OpeningDevice=object,
            STATE_LOCK=threading.RLock(),
            NODE_STATE={1: {}},
            get_node_state_key=lambda _: 1,
            _node_is_moving_for_refresh=lambda *_: False,
            parse_position=Mock(side_effect=[10, 20]),
            capture_klf_connection=lambda: token,
            _refresh_node_status=AsyncMock(return_value=True),
            klf_connection_is_current=lambda t: t is token,
            note_klf_runtime_success=Mock(),
            on_node_update=AsyncMock(),
            time=time,
            asyncio=SimpleNamespace(
                sleep=AsyncMock(side_effect=[None, asyncio.CancelledError]),
                wait_for=asyncio.wait_for,
                CancelledError=asyncio.CancelledError,
            ),
        )
        await ns["status_refresh_task"]()
        ns["note_klf_runtime_success"].assert_called_once_with("status_refresh", token)
        ns["on_node_update"].assert_awaited_once_with(node)

    def bridge_functions(self):
        import ast
        import logging

        path = Path(__file__).resolve().parents[1] / "bin/vlx2mqtt.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        functions = [
            n
            for n in tree.body
            if getattr(n, "name", "") in {"status_refresh_task", "request_klf_reconnect"}
        ]
        ns = dict(logging=logging, RECONNECT_EVENT=asyncio.Event(), KLF_SESSION_ACTIVE=False)
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), "exec"), ns)
        return ns
