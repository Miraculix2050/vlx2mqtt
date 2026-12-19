"""Durable shutdown evidence outside LoxBerry's volatile plugin log directory."""

import json
import logging
import os
import tempfile
from datetime import datetime, timezone


class ShutdownHistory:
    def __init__(self, path):
        self.path = path
        self.report = {}
        try:
            with open(path, encoding="utf-8") as source:
                saved = json.load(source)
            if isinstance(saved, dict):
                self.report = saved
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            logging.warning("Could not read previous KLF shutdown report")

    def save(self, report):
        self.report = dict(report)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=os.path.dirname(self.path),
                prefix=".shutdown-",
                delete=False,
            ) as target:
                temporary = target.name
                os.chmod(temporary, 0o600)
                json.dump(self.report, target)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temporary, self.path)
            temporary = None
            if hasattr(os, "O_DIRECTORY"):
                descriptor = os.open(os.path.dirname(self.path), os.O_DIRECTORY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            return True
        except OSError:
            logging.exception("Could not persist KLF shutdown report")
            return False
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass

    def boot_wait_remaining(self, now=None):
        now = datetime.now(timezone.utc) if now is None else now
        try:
            deadline = datetime.fromisoformat(self.report.get("boot_wait_until", ""))
            if deadline.tzinfo is None:
                return 0.0
            # Corrupt or future-dated state must never cause an unbounded wait.
            return max(0.0, min(30.0, (deadline - now).total_seconds()))
        except (ValueError, TypeError):
            return 0.0
