"""Report recovery outcomes, never individual escalation stages."""

import json
import logging
import os
import uuid
from datetime import datetime, timezone


class RecoveryNotices:
    def __init__(self, *, enabled, emit, history_path):
        self.enabled = enabled
        self.emit = emit
        self.history_path = history_path
        self.state = {
            "active": False,
            "failure_reported": False,
            "path": "reconnect",
            "episode": "",
            "outbox": [],
        }
        try:
            with open(history_path, encoding="utf-8") as source:
                saved = json.load(source)
            if isinstance(saved, dict) and saved.get("path") in (
                "reconnect",
                "api_attempt",
                "api",
                "api_unconfirmed",
                "external",
            ):
                self.state.update({key: saved[key] for key in self.state if key in saved})
                outbox = saved.get("outbox", [])
                self.state["outbox"] = [
                    item
                    for item in (outbox if isinstance(outbox, list) else [])
                    if isinstance(item, dict)
                    and item.get("result") in ("success", "failed")
                    and item.get("path")
                    in ("reconnect", "api_attempt", "api", "api_unconfirmed", "external")
                ]

        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            logging.warning("Could not load recovery notification history")

    def _save(self):
        try:
            with open(self.history_path + ".tmp", "w", encoding="utf-8") as target:
                json.dump(self.state, target)
            os.replace(self.history_path + ".tmp", self.history_path)
            return True
        except OSError:
            logging.warning("Could not save recovery notification history")
            return False

    def begin(self):
        if not self.state["active"]:
            self.state.update(
                active=True, failure_reported=False, path="reconnect", episode=str(uuid.uuid4())
            )
            self._save()

    def stage(self, path):
        self.begin()
        self.state["path"] = path
        self._save()

    def failure(self, *, final):
        self.begin()
        if not final or not self.enabled or self.state["failure_reported"]:
            return
        self._enqueue("failed")
        self.state["failure_reported"] = True
        self._save()

    def success(self):
        if not self.state["active"]:
            return  # Normal startup and healthy operations are not recovery.
        if self.enabled:
            self._enqueue("success")
        self.state["active"] = False
        self._save()

    def _enqueue(self, result):
        payload = self._payload(result)
        self.state["outbox"].append(payload)
        self._save()  # Persist before scheduling any subprocess.
        try:
            self.emit(payload)
        except Exception:
            logging.exception("Could not wake recovery notification worker")

    def pending(self):
        return self.state["outbox"][0] if self.enabled and self.state["outbox"] else None

    def acknowledge(self, payload):
        if self.state["outbox"] and self.state["outbox"][0] == payload:
            self.state["outbox"].pop(0)
            if not self._save():
                self.state["outbox"].insert(0, payload)
                return False
            return True
        return False

    def _payload(self, result):
        return {
            "result": result,
            "path": self.state["path"],
            "episode": self.state["episode"],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
