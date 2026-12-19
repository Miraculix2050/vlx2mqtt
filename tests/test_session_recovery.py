import asyncio

import importlib.util

import logging

from pathlib import Path

import sys

import tempfile

from types import SimpleNamespace

import unittest

from unittest.mock import AsyncMock, Mock, patch

from test_api_powercycle import bridge_definitions

from klf_connection import ManagedPyVLX, RecoveryState, PyVLX, PyVLXException


class SessionReplacementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.state = RecoveryState()
        self.gateways = []
        self.reboots = AsyncMock(return_value=True)
        self.events = []

        async def connect(gateway):
            gateway.connection.connected = True
            gateway.connection.transport = Mock()
            await gateway.ensure_connected()

        self.connect = connect
        self.patcher = patch.object(PyVLX, "connect", connect)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    async def asyncTearDown(self):
        for gateway in self.gateways:
            await gateway.aclose()

    def gateway(self):
        gateway = ManagedPyVLX(
            host="192.0.2.1",
            password="unused",
            recovery_state=self.state,
            api_powercycle_enabled=True,
            boot_wait=0,
            on_recovery=lambda state, detail: self.events.append(state),
        )
        gateway.klf200.reboot = self.reboots
        self.gateways.append(gateway)
        return gateway

    async def test_initial_start_silent_then_replaced_session_reboots_once(self):
        old = self.gateway()
        await old.ensure_connected()
        self.reboots.assert_not_awaited()
        await old.aclose()
        new = self.gateway()
        await new.ensure_connected()
        self.reboots.assert_awaited_once()
        self.assertIn("completed", self.events)
        self.assertFalse(self.state.api_recovery_pending)
        await new.ensure_connected()
        self.reboots.assert_awaited_once()

    async def test_uncertain_reboot_is_not_repeated_by_replacement_client(self):
        await self.gateway().ensure_connected()
        second = self.gateway()
        self.reboots.side_effect = PyVLXException("confirmation lost")
        with self.assertRaises(PyVLXException):
            await second.ensure_connected()
        self.assertTrue(self.state.api_recovery_pending)
        await second.aclose()
        await self.gateway().ensure_connected()
        self.reboots.assert_awaited_once()
        self.assertIn("recovered", self.events)

    async def test_confirmed_reboot_failed_login_retries_login_only(self):
        await self.gateway().ensure_connected()
        count = 0

        async def fail_post_boot(gateway):
            nonlocal count
            count += 1
            if count == 2:
                raise PyVLXException("post-boot login unavailable")
            await self.connect(gateway)

        with patch.object(PyVLX, "connect", fail_post_boot):
            with self.assertRaises(PyVLXException):
                await self.gateway().ensure_connected()
        self.assertTrue(self.state.api_recovery_pending)
        self.assertTrue(self.state.reboot_confirmed)
        await self.gateway().ensure_connected()
        self.reboots.assert_awaited_once()
        self.assertIn("completed", self.events)

    async def test_external_takeover_between_clients_discards_pending_api(self):
        self.state.api_recovery_pending = True
        self.state.reboot_confirmed = True
        ns = dict(
            api_recovery_has_priority=lambda: False,
            KLF_RECOVERY=self.state,
            pyvlx=None,
            time=SimpleNamespace(time=lambda: 100),
            CFG={"external_recovery_grace": 120, "external_recovery_topic": "test/recovery"},
            logging=logging,
            mqtt_connected=True,
            publish_service_status=Mock(),
            publish_bridge_status=Mock(),
            publish_recovery_status=Mock(),
        )
        bridge_definitions({"request_external_recovery"}, ns)
        ns["request_external_recovery"]("klf_disconnected")
        self.assertFalse(self.state.api_recovery_pending)
        self.assertFalse(self.state.reboot_confirmed)
        self.assertTrue(ns["RECOVERY_REQUESTED"])

    async def test_setup_failure_does_not_queue_another_supervisor_rebuild(self):
        gateway = self.gateway()
        gateway._ever_connected = True
        gateway._setup_owner = asyncio.current_task()
        reconnect = Mock()
        ns = dict(
            pyvlx=gateway,
            api_powercycle_active=lambda: False,
            note_klf_runtime_failure=Mock(),
            request_klf_reconnect=reconnect,
            PyVLXException=PyVLXException,
            publish_bridge_status=Mock(),
        )
        bridge_definitions({"on_klf_connection_state"}, ns)
        ns["on_klf_connection_state"](False, "login failed")
        reconnect.assert_not_called()
        ns["note_klf_runtime_failure"].assert_not_called()
        ns["KLF_SESSION_ACTIVE"] = True
        ns["on_klf_connection_state"](False, "implicit reconnect failed")
        reconnect.assert_called_once()
