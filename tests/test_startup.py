"""Exercise the production client factory and first node query without a KLF."""

import asyncio
import builtins
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


class StartupTests(unittest.TestCase):
    def test_initial_connection_and_external_grace(self):
        # The bridge configures process-wide logging and patches PyVLX on import.
        subprocess.run([sys.executable, "-B", __file__], check=True, timeout=30)


class NetworkBoundary(Exception):
    """Stop before opening a real TLS connection."""


async def check_startup(directory):
    bridge = Path(__file__).resolve().parents[1] / "bin"
    sys.path.insert(0, str(bridge))
    config = directory / "config.cfg"
    config.write_text(
        f"[vlx2mqtt]\nlogfile = {(directory / 'bridge.log').as_posix()}\n",
        encoding="utf-8",
    )
    original_open = builtins.open

    def isolated_open(file, *args, **kwargs):
        if str(file).startswith("/opt/loxberry/data/plugins/vlx2mqtt/"):
            file = directory / Path(file).name
        return original_open(file, *args, **kwargs)

    sys.argv = [str(bridge / "vlx2mqtt.py"), str(config)]
    with patch("builtins.open", isolated_open):
        import vlx2mqtt as app

        case = unittest.TestCase()
        for enabled in (False, True):
            app.CFG["api_powercycle_enabled"] = enabled
            app.RECOVERY_REQUESTED = False
            client = app.pyvlx = app._create_pyvlx_client(asyncio.Event())
            with patch.object(
                asyncio.get_running_loop(), "create_connection", side_effect=NetworkBoundary
            ) as connect:
                with case.assertRaises(NetworkBoundary):
                    await client.load_nodes()
                connect.assert_awaited_once()
                connect.reset_mock()

                app.RECOVERY_REQUESTED = True
                app.WAIT_UNTIL_AFTER_RECOVERY = time.time() + 120
                with case.assertRaisesRegex(app.PyVLXException, "grace period"):
                    await client.load_nodes()
                connect.assert_not_awaited()

                app.WAIT_UNTIL_AFTER_RECOVERY = time.time() - 1
                with case.assertRaises(NetworkBoundary):
                    await client.load_nodes()
                connect.assert_awaited_once()


if __name__ == "__main__":
    import logging

    with tempfile.TemporaryDirectory() as temp:
        try:
            asyncio.run(check_startup(Path(temp)))
        finally:
            logging.shutdown()
