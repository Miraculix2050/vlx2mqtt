"""Import the complete notification-enabled bridge without networking or target paths."""

import asyncio
import builtins
import importlib.util
import logging
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_api_powercycle  # Make the local bin directory importable.
from pyvlx.api.frames.frame_command_send import FrameCommandSendRequest


class NotificationImportTests(unittest.TestCase):
    def test_module_wires_disabled_notification_worker_and_api_factory(self):
        original_payload = FrameCommandSendRequest.get_payload
        handlers = logging.root.handlers[:]
        level = logging.root.level
        original_open = builtins.open
        try:
            with tempfile.TemporaryDirectory() as directory:
                base = Path(directory)
                config = base / "config.cfg"
                config.write_text(
                    "[vlx2mqtt]\nlogfile = " + (base / "bridge.log").as_posix() + "\n",
                    encoding="utf-8",
                )
                path = Path(__file__).resolve().parents[1] / "bin/vlx2mqtt.py"
                spec = importlib.util.spec_from_file_location("notification_import_smoke", path)
                module = importlib.util.module_from_spec(spec)

                def isolated_open(file, *args, **kwargs):
                    if str(file).startswith("/opt/loxberry/data/plugins/vlx2mqtt/"):
                        file = base / Path(str(file)).name
                    return original_open(file, *args, **kwargs)

                with (
                    patch.object(sys, "argv", [str(path), str(config)]),
                    patch("builtins.open", isolated_open),
                ):
                    spec.loader.exec_module(module)
                self.assertFalse(module.CFG["recovery_notifications_enabled"])
                self.assertFalse(module.RECOVERY_NOTICES.enabled)
                self.assertIsNone(module.RECOVERY_NOTICES.pending())
                self.assertTrue(callable(module.recovery_notification_worker))
                client = module._create_pyvlx_client(asyncio.Event())
                self.assertIs(client.recovery_state, module.KLF_RECOVERY)
                module.mqttc._sock_close()
                for handler in logging.root.handlers:
                    handler.close()
        finally:
            FrameCommandSendRequest.get_payload = original_payload
            logging.root.handlers = handlers
            logging.root.setLevel(level)
