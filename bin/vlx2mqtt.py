#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
vlx2mqtt.py
"""

import configparser
import concurrent.futures
import asyncio
import json
import math
import logging
import os
import re
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from logging.handlers import WatchedFileHandler
from typing import Any, Optional

import paho.mqtt.client as mqtt
from pyvlx import OpeningDevice, PyVLX
from klf_connection import ManagedPyVLX, RecoveryState
from recovery_notifications import RecoveryNotices
from pyvlx.exception import PyVLXException

try:
    from pyvlx.const import NodeTypeWithSubtype
except Exception:
    NodeTypeWithSubtype = None

# ============================================================
# pyvlx payload patch
# ============================================================

PYVLX_PATCH_FAILED = False


def apply_pyvlx_patch():
    global PYVLX_PATCH_FAILED
    try:
        from pyvlx.api.frames.frame_command_send import FrameCommandSendRequest

        def patched_get_payload(self):
            assert self.session_id is not None

            ret = bytearray()
            ret += bytes([self.session_id >> 8 & 0xFF, self.session_id & 0xFF])
            ret += bytes([self.originator.value])
            ret += bytes([self.priority.value])
            ret += bytes([self.active_parameter])
            ret += bytes([self.fpi1])
            ret += bytes([self.fpi2])

            param = 0
            try:
                param = int(self.parameter)
            except Exception:
                try:
                    raw = getattr(self.parameter, "position_percent", None)
                    if raw is not None:
                        raw = int(raw)
                        if raw == 100:
                            param = 200
                        elif raw == 0:
                            param = 0
                        else:
                            param = int(raw * 2)
                except Exception:
                    param = 0

            ret += bytes([param & 0xFF])
            ret += bytes([0, 0, 0])
            ret += bytes(30)
            ret += bytes([len(self.node_ids)])
            if len(self.node_ids) > 20:
                raise ValueError(
                    f"pyvlx patch: {len(self.node_ids)} node_ids exceed frame capacity (max 20)"
                )
            ret += bytes(self.node_ids)
            ret += bytes(20 - len(self.node_ids))
            ret += bytes([0])
            ret += bytes([0, 0])
            ret += bytes([0])

            if len(ret) != 66:
                raise RuntimeError(f"Payload len wrong: {len(ret)} (expected 66)")

            return bytes(ret)

        FrameCommandSendRequest.get_payload = patched_get_payload
        logging.ok("Applied pyvlx payload patch")
    except Exception:
        PYVLX_PATCH_FAILED = True
        logging.exception(
            "Failed to apply pyvlx patch - bridge continues with upstream payload builder (degraded)"
        )


# ============================================================
# Configuration
# ============================================================
DEFAULT_CFG = {
    "klf_host": "VELUX-KLF.fritz.box",
    "klf_pw": "",
    "mqtt_host": "127.0.0.1",
    "mqtt_port": 1883,
    "mqtt_user": "loxberry",
    "mqtt_pw": "",
    "mqtt_tls": False,
    "mqtt_tls_cafile": "",
    "mqtt_tls_certfile": "",
    "mqtt_tls_keyfile": "",
    "mqtt_tls_insecure": False,
    "root_topic": "vlx2mqtt",
    "initial_delay": 2.5,
    "connect_timeout": 30.0,
    "moving_timeout": 60.0,
    "backoff_max": 30.0,
    "verbose": False,
    "logfile": "/opt/loxberry/log/plugins/vlx2mqtt/vlx2mqtt.log",
    "log_max_bytes": 5 * 1024 * 1024,
    "log_backup_count": 5,
    "api_powercycle_enabled": False,
    "recovery_notifications_enabled": False,
    "external_recovery_enabled": False,
    "external_recovery_threshold": 4,
    "runtime_recovery_command_weight": 2,
    "runtime_recovery_rain_weight": 1,
    "external_recovery_cooldown": 1800.0,
    "external_recovery_grace": 120.0,
    "external_recovery_topic": "vlx2mqtt/recovery/powercycle_required",
    "preventive_recovery_hours": 0.0,
    "topic_identifier": "name",
    "rain_poll_interval": 300,
    "rain_read_timeout": 15.0,
    "rain_skip_during_recovery": True,
    "klf_reconnect_stale_seconds": 3600,
    "status_refresh_interval": 300,
    "publish_rain_raw_limit": False,
    "event_monitor_interval": 60,
    "event_stale_warn_seconds": 900,
}

LOGFORMAT = "%(asctime)-15s <%(levelname)s> %(message)s"

# LoxBerry Log Manager recognizes tags like <INFO>, <OK>, <WARNING>, <ERROR>.
OK_LEVEL = 25
logging.addLevelName(OK_LEVEL, "OK")

def log_ok(message: str, *args, **kwargs) -> None:
    logging.getLogger().log(OK_LEVEL, message, *args, **kwargs)

setattr(logging, "ok", log_ok)


def _cfg_bool(value, default=False):
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _valid_topic_name(value):
    """Return value if it is a safe literal MQTT topic name, else None."""
    txt = str(value or "").strip().strip("/")
    if not txt or len(txt) > 200:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_\-]+(/[A-Za-z0-9_\-]+)*", txt):
        return None
    return txt


def _cfg_int(sec, key, default):
    try:
        return int(sec.getint(key, fallback=default))
    except Exception as exc:
        print(f"WARNING: invalid integer for {key} ({exc}), using default {default!r}", file=sys.stderr)
        return default


def _cfg_float(sec, key, default):
    try:
        return float(sec.getfloat(key, fallback=default))
    except Exception as exc:
        print(f"WARNING: invalid number for {key} ({exc}), using default {default!r}", file=sys.stderr)
        return default


def _cfg_str(sec, key, default):
    try:
        return sec.get(key, fallback=default)
    except Exception:
        return default


def load_cfg_file(path: str) -> dict:
    cfg = DEFAULT_CFG.copy()

    # interpolation=None is essential: passwords may legitimately contain '%'.
    parser = configparser.ConfigParser(interpolation=None)
    try:
        read_files = parser.read(path, encoding="utf-8")
    except Exception as exc:
        print(f"WARNING: config file unreadable ({exc}): {path}", file=sys.stderr)
        return cfg

    if not read_files:
        print(f"WARNING: config file not found or unreadable: {path}", file=sys.stderr)
        return cfg

    section = "vlx2mqtt" if parser.has_section("vlx2mqtt") else "DEFAULT"
    sec = parser[section]

    cfg["klf_host"] = _cfg_str(sec, "klf_host", cfg["klf_host"])
    cfg["klf_pw"] = _cfg_str(sec, "klf_pw", cfg["klf_pw"])
    cfg["mqtt_host"] = _cfg_str(sec, "mqtt_host", cfg["mqtt_host"])
    cfg["mqtt_port"] = _cfg_int(sec, "mqtt_port", cfg["mqtt_port"])
    if not (1 <= cfg["mqtt_port"] <= 65535):
        print(f"WARNING: mqtt_port {cfg['mqtt_port']} out of range, using {DEFAULT_CFG['mqtt_port']}", file=sys.stderr)
        cfg["mqtt_port"] = DEFAULT_CFG["mqtt_port"]
    cfg["mqtt_user"] = _cfg_str(sec, "mqtt_user", cfg["mqtt_user"])
    cfg["mqtt_pw"] = _cfg_str(sec, "mqtt_pw", cfg["mqtt_pw"])
    cfg["mqtt_tls"] = _cfg_bool(_cfg_str(sec, "mqtt_tls", str(cfg["mqtt_tls"])), default=cfg["mqtt_tls"])
    cfg["mqtt_tls_cafile"] = _cfg_str(sec, "mqtt_tls_cafile", cfg["mqtt_tls_cafile"]).strip()
    cfg["mqtt_tls_certfile"] = _cfg_str(sec, "mqtt_tls_certfile", cfg["mqtt_tls_certfile"]).strip()
    cfg["mqtt_tls_keyfile"] = _cfg_str(sec, "mqtt_tls_keyfile", cfg["mqtt_tls_keyfile"]).strip()
    cfg["mqtt_tls_insecure"] = _cfg_bool(_cfg_str(sec, "mqtt_tls_insecure", str(cfg["mqtt_tls_insecure"])), default=cfg["mqtt_tls_insecure"])
    _root = _valid_topic_name(_cfg_str(sec, "root_topic", cfg["root_topic"]))
    if _root is None:
        print("WARNING: invalid root_topic, using default 'vlx2mqtt'", file=sys.stderr)
        _root = DEFAULT_CFG["root_topic"]
    cfg["root_topic"] = _root
    cfg["initial_delay"] = _cfg_float(sec, "initial_delay", cfg["initial_delay"])
    cfg["connect_timeout"] = _cfg_float(sec, "connect_timeout", cfg["connect_timeout"])
    cfg["moving_timeout"] = _cfg_float(sec, "moving_timeout", cfg["moving_timeout"])
    cfg["backoff_max"] = _cfg_float(sec, "backoff_max", cfg["backoff_max"])
    for _k in ("connect_timeout", "moving_timeout", "backoff_max"):
        if cfg[_k] <= 0:
            print(f"WARNING: {_k}={cfg[_k]} must be > 0, using default {DEFAULT_CFG[_k]}", file=sys.stderr)
            cfg[_k] = DEFAULT_CFG[_k]
    if cfg["initial_delay"] < 0:
        cfg["initial_delay"] = DEFAULT_CFG["initial_delay"]
    cfg["verbose"] = _cfg_bool(
        _cfg_str(sec, "verbose", str(cfg["verbose"])),
        default=cfg["verbose"],
    )
    cfg["logfile"] = _cfg_str(sec, "logfile", cfg["logfile"])
    cfg["log_max_bytes"] = _cfg_int(sec, "log_max_bytes", cfg["log_max_bytes"])
    if cfg["log_max_bytes"] < 102400:
        print("WARNING: log_max_bytes too small, using default", file=sys.stderr)
        cfg["log_max_bytes"] = DEFAULT_CFG["log_max_bytes"]
    cfg["log_backup_count"] = _cfg_int(sec, "log_backup_count", cfg["log_backup_count"])
    if cfg["log_backup_count"] < 0 or cfg["log_backup_count"] > 20:
        print("WARNING: log_backup_count out of range (0..20), using default", file=sys.stderr)
        cfg["log_backup_count"] = DEFAULT_CFG["log_backup_count"]
    cfg["api_powercycle_enabled"] = _cfg_bool(_cfg_str(sec, "api_powercycle_enabled", "false"), False)
    cfg["recovery_notifications_enabled"] = _cfg_bool(_cfg_str(sec, "recovery_notifications_enabled", "false"), False)
    cfg["external_recovery_enabled"] = _cfg_bool(
        _cfg_str(sec, "external_recovery_enabled", str(cfg["external_recovery_enabled"])),
        default=cfg["external_recovery_enabled"],
    )
    cfg["external_recovery_threshold"] = _cfg_int(sec, "external_recovery_threshold", cfg["external_recovery_threshold"])
    if cfg["external_recovery_threshold"] < 1:
        cfg["external_recovery_threshold"] = DEFAULT_CFG["external_recovery_threshold"]
    cfg["runtime_recovery_command_weight"] = _cfg_int(sec, "runtime_recovery_command_weight", cfg["runtime_recovery_command_weight"])
    if cfg["runtime_recovery_command_weight"] < 1:
        cfg["runtime_recovery_command_weight"] = DEFAULT_CFG["runtime_recovery_command_weight"]
    cfg["runtime_recovery_rain_weight"] = _cfg_int(sec, "runtime_recovery_rain_weight", cfg["runtime_recovery_rain_weight"])
    if cfg["runtime_recovery_rain_weight"] < 1:
        cfg["runtime_recovery_rain_weight"] = DEFAULT_CFG["runtime_recovery_rain_weight"]
    cfg["external_recovery_cooldown"] = _cfg_float(sec, "external_recovery_cooldown", cfg["external_recovery_cooldown"])
    if cfg["external_recovery_cooldown"] < 0:
        cfg["external_recovery_cooldown"] = DEFAULT_CFG["external_recovery_cooldown"]
    cfg["external_recovery_grace"] = _cfg_float(sec, "external_recovery_grace", cfg["external_recovery_grace"])
    if cfg["external_recovery_grace"] < 0:
        cfg["external_recovery_grace"] = DEFAULT_CFG["external_recovery_grace"]
    _ext_topic = _valid_topic_name(_cfg_str(sec, "external_recovery_topic", cfg["external_recovery_topic"]))
    if _ext_topic is None:
        print("WARNING: invalid external_recovery_topic, deriving it from root_topic", file=sys.stderr)
        _ext_topic = f"{cfg['root_topic']}/recovery/powercycle_required"
    cfg["external_recovery_topic"] = _ext_topic
    cfg["preventive_recovery_hours"] = _cfg_float(sec, "preventive_recovery_hours", cfg["preventive_recovery_hours"])
    if cfg["preventive_recovery_hours"] < 0:
        cfg["preventive_recovery_hours"] = DEFAULT_CFG["preventive_recovery_hours"]
    cfg["topic_identifier"] = _cfg_str(sec, "topic_identifier", cfg["topic_identifier"]).strip().lower()
    if cfg["topic_identifier"] not in ("name", "node_id"):
        cfg["topic_identifier"] = DEFAULT_CFG["topic_identifier"]
    cfg["rain_poll_interval"] = _cfg_int(sec, "rain_poll_interval", cfg["rain_poll_interval"])
    if cfg["rain_poll_interval"] < 1:
        cfg["rain_poll_interval"] = DEFAULT_CFG["rain_poll_interval"]
    cfg["rain_read_timeout"] = _cfg_float(sec, "rain_read_timeout", cfg["rain_read_timeout"])
    if cfg["rain_read_timeout"] <= 0:
        cfg["rain_read_timeout"] = DEFAULT_CFG["rain_read_timeout"]
    cfg["rain_skip_during_recovery"] = _cfg_bool(
        _cfg_str(sec, "rain_skip_during_recovery", str(cfg["rain_skip_during_recovery"])),
        default=cfg["rain_skip_during_recovery"],
    )
    cfg["publish_rain_raw_limit"] = _cfg_bool(
        _cfg_str(sec, "publish_rain_raw_limit", str(cfg["publish_rain_raw_limit"])),
        default=cfg["publish_rain_raw_limit"],
    )
    cfg["event_monitor_interval"] = _cfg_int(sec, "event_monitor_interval", cfg["event_monitor_interval"])
    if cfg["event_monitor_interval"] < 1:
        cfg["event_monitor_interval"] = DEFAULT_CFG["event_monitor_interval"]
    cfg["event_stale_warn_seconds"] = _cfg_int(sec, "event_stale_warn_seconds", cfg["event_stale_warn_seconds"])
    if cfg["event_stale_warn_seconds"] < 0:
        cfg["event_stale_warn_seconds"] = DEFAULT_CFG["event_stale_warn_seconds"]
    cfg["klf_reconnect_stale_seconds"] = _cfg_int(sec, "klf_reconnect_stale_seconds", cfg["klf_reconnect_stale_seconds"])
    if cfg["klf_reconnect_stale_seconds"] < 0:
        cfg["klf_reconnect_stale_seconds"] = DEFAULT_CFG["klf_reconnect_stale_seconds"]
    cfg["status_refresh_interval"] = _cfg_int(sec, "status_refresh_interval", cfg["status_refresh_interval"])
    if cfg["status_refresh_interval"] < 0:
        cfg["status_refresh_interval"] = DEFAULT_CFG["status_refresh_interval"]
    elif 0 < cfg["status_refresh_interval"] < 30:
        print("WARNING: status_refresh_interval below 30s clamped to 30 (KLF load)", file=sys.stderr)
        cfg["status_refresh_interval"] = 30

    return cfg


CFG_PATH = sys.argv[1] if len(sys.argv) > 1 else "/opt/loxberry/config/plugins/vlx2mqtt/vlx2mqtt.cfg"
CFG = load_cfg_file(CFG_PATH)
LOGFILE = CFG["logfile"]

# ============================================================
# Help functions
# ============================================================

def normalize_from_device(raw: Any) -> Optional[int]:
    """Convert raw VELUX values safely to 0..100."""
    try:
        txt = str(raw).replace("%", "").strip()
        if txt.upper() in ("UNKNOWN", "CURRENT", ""):
            return None
        v = int(float(txt))
    except Exception:
        return None

    # Velux often delivers 0..200 (raw 124 is a genuine 62% - must not be suppressed)
    if v > 100:
        v = int(v / 2)

    if v < 0:
        v = 0
    elif v > 100:
        v = 100

    return v


def scale_to_device(v_raw: Any) -> Optional[int]:
    try:
        v = int(round(float(v_raw)))
    except Exception:
        return None
    if v < 0 or v > 100:
        return None
    return int(v * 2)


def parse_target(node, st: dict) -> Optional[int]:
    """
    Read target position robustly.
    """
    target = None

    try:
        target_raw = getattr(node.target, "position_percent", None)
        if target_raw is not None:
            raw_upper = str(target_raw).upper().strip()
            if raw_upper != "CURRENT":
                target = normalize_from_device(target_raw)
    except Exception:
        target = None

    if st.get("stop_in_progress", False):
        return target

    if target is None:
        pt = st.get("pending_target")
        if isinstance(pt, int):
            target = pt

    if target is None:
        lt = st.get("last_target")
        if isinstance(lt, int):
            target = lt

    return target


def _raw_int(value) -> Optional[int]:
    try:
        return int(float(str(value).replace("%", "").strip()))
    except Exception:
        return None


def _is_initial_unknown_position(node, st: dict) -> bool:
    """Raw 124 (=62%) before any real position was seen is the KLF initial
    unknown sentinel: right after load_nodes() every node reports 124, the
    real position follows with the first status frames. Once a genuine
    position was seen, 124 is a real 62% and must be accepted."""
    # Per-session gate: _register_node_callbacks resets session_position_seen
    # on every (re)connect, so the sentinel is suppressed again after an
    # in-process KLF reconnect until a real position arrives this session.
    if st.get("session_position_seen"):
        return False
    raw = _raw_int(getattr(getattr(node, "position", None), "position_percent", None))
    return raw == 124


def _is_initial_unknown_target(node, st: dict) -> bool:
    if st.get("session_position_seen"):
        return False
    raw = _raw_int(getattr(getattr(node, "target", None), "position_percent", None))
    return raw == 124


def parse_position(node) -> Optional[int]:
    try:
        raw = getattr(node.position, "position_percent", None)
        return normalize_from_device(raw)
    except Exception:
        return None


def get_run_status(node) -> str:
    try:
        rs = getattr(node, "last_frame_run_status", None)
        return str(rs) if rs is not None else ""
    except Exception:
        return ""


def get_state(node) -> str:
    try:
        st = getattr(node, "last_frame_state", None)
        return str(st).upper() if st is not None else ""
    except Exception:
        return ""

def parse_remaining_time(node) -> Optional[int]:
    """
    Read remaining_time from the node.
    """
    candidates = [
        getattr(node, "remaining_time", None),
        getattr(node, "last_frame_remaining_time", None),
        getattr(getattr(node, "position", None), "remaining_time", None),
        getattr(getattr(node, "target", None), "remaining_time", None),
    ]

    for cand in candidates:
        if cand is None:
            continue

        try:
            if isinstance(cand, (int, float)):
                v = int(cand)
                if v >= 0:
                    return v
                continue
        except Exception:
            pass

        try:
            txt = str(cand).strip()
        except Exception:
            continue

        if not txt:
            continue

        m = re.search(r"(-?\d+)", txt)
        if not m:
            continue

        try:
            v = int(m.group(1))
            if v >= 0:
                return v
        except Exception:
            continue

    return None


def should_be_moving(st: dict, pos: Optional[int], target: Optional[int], run_status: str, state_str: str) -> bool:
    """
    Robust moving state logic.
    """
    rs = str(run_status or "").upper()
    state_u = str(state_str or "").upper().strip()

    cmd_ts = st.get("command_ts")
    recent_cmd = False
    if cmd_ts:
        recent_cmd = (time.time() - cmd_ts) < 20.0

    # "INACTIVE" contains "ACTIVE" - exclude it explicitly.
    active = "INACTIVE" not in rs and any(k in rs for k in (
        "EXECUTION_ACTIVE",
        "EXECUTING",
        "RUNNING",
        "IN_PROGRESS",
        "ACTIVE",
    ))

    completed = any(k in rs for k in (
        "EXECUTION_COMPLETED",
        "COMMAND_COMPLETED_OK",
        "COMPLETED",
        "DONE",
    )) or ("DONE" in state_u)

    if st.get("stop_in_progress", False):
        stop_request_pos = st.get("stop_request_pos")

        if pos is not None and target is not None and abs(pos - target) <= 1:
            return False

        if (
            stop_request_pos is not None
            and pos is not None
            and pos != stop_request_pos
        ):
            return False

        if completed:
            return False

        return True

    if state_u in ("2", "3", "4"):
        return True

    if state_u == "5":
        return False

    if active:
        return True

    if pos is not None and target is not None and abs(pos - target) <= 1:
        return False

    if completed:
        return False

    # A stale/last target alone does not prove movement; require a recent
    # bridge-issued command (manual moves report ACTIVE run_status instead).
    if recent_cmd and target is not None and pos is not None and abs(pos - target) > 1:
        return True

    return False


def sanitize_topic_part(value: Any) -> str:
    txt = str(value).strip()
    txt = txt.replace(" ", "_")
    safe = []
    for ch in txt:
        if ch.isalnum() or ch in ("_", "-"):
            safe.append(ch)
        else:
            safe.append("_")
    return "".join(safe)


def get_topic_identifier_mode() -> str:
    mode = str(CFG.get("topic_identifier", "name")).strip().lower()
    return "node_id" if mode == "node_id" else "name"


def get_node_state_key(node) -> str:
    node_id = getattr(node, "node_id", None)
    if node_id is not None:
        return f"id:{node_id}"
    return f"name:{getattr(node, 'name', '')}"


def _topic_id_map() -> dict:
    # Called from both the paho thread and the asyncio thread: serialize
    # cache read/write so a matching sig can never pair with a stale map.
    with _TOPIC_MAP_LOCK:
        return _topic_id_map_unlocked()


def _topic_id_map_unlocked() -> dict:
    """Map node-state-key -> topic identifier, resolving sanitized-name collisions.

    Nodes whose sanitized name is empty or collides with another node fall
    back to their numeric node_id, so commands can never silently address
    the wrong physical device.
    """
    try:
        nodes = [n for n in getattr(pyvlx, "nodes", []) if isinstance(n, OpeningDevice)]
    except Exception:
        nodes = []

    sig = tuple((getattr(n, "node_id", None), str(getattr(n, "name", "") or "")) for n in nodes)
    cache = _TOPIC_ID_MAP_CACHE
    if cache.get("sig") == sig:
        return cache.get("map", {})

    sanitized = {}
    counts = {}
    for n in nodes:
        s = sanitize_topic_part(getattr(n, "name", "") or "")
        sanitized[get_node_state_key(n)] = s
        if s:
            counts[s] = counts.get(s, 0) + 1

    result = {}
    mode_node_id = get_topic_identifier_mode() == "node_id"
    for n in nodes:
        key = get_node_state_key(n)
        nid = getattr(n, "node_id", None)
        s = sanitized.get(key, "")
        if mode_node_id:
            result[key] = str(nid) if nid is not None else (s or "unknown")
        elif s and counts.get(s, 0) == 1:
            result[key] = s
        elif nid is not None:
            result[key] = str(nid)
        else:
            result[key] = s or "unknown"

    cache["sig"] = sig
    cache["map"] = result
    return result


def get_node_topic_id(node) -> str:
    """
    Identifier: node.name / node.node_id
    """
    key = get_node_state_key(node)
    topic_map = _topic_id_map()
    if key in topic_map:
        return topic_map[key]

    if get_topic_identifier_mode() == "node_id":
        node_id = getattr(node, "node_id", None)
        if node_id is not None:
            return str(node_id)

    name = getattr(node, "name", None)
    if name:
        s = sanitize_topic_part(name)
        if s:
            return s

    node_id = getattr(node, "node_id", None)
    if node_id is not None:
        return str(node_id)

    return "unknown"


def build_node_topic(node, suffix: str) -> str:
    return f"{CFG['root_topic']}/{get_node_topic_id(node)}/{suffix}"


def node_matches_identifier(node, identifier: str, exact_only: bool = False, allow_legacy_name: bool = True) -> bool:
    """
    Check whether a received identifier matches this node.
    """
    ident = str(identifier).strip()
    if ident == get_node_topic_id(node):
        return True
    if exact_only:
        return False

    if get_topic_identifier_mode() == "node_id":
        node_id = getattr(node, "node_id", None)
        return node_id is not None and ident == str(node_id)

    name = getattr(node, "name", None)
    if allow_legacy_name and name and ident == sanitize_topic_part(name):
        return True

    node_id = getattr(node, "node_id", None)
    if node_id is not None and ident == str(node_id):
        return True

    return False


def find_node_by_identifier(identifier: str):
    nodes = [n for n in getattr(pyvlx, "nodes", []) if isinstance(n, OpeningDevice)]
    # Pass 1: exact (collision-resolved) topic id wins.
    for node in nodes:
        if node_matches_identifier(node, identifier, exact_only=True):
            return node
    # Pass 2: legacy identifiers (sanitized name / numeric node_id).
    # The legacy NAME match is only allowed when the sanitized name is
    # unique - for colliding names it would silently address the first
    # matching device (wrong-device commands via old topics).
    _san_counts = {}
    for _n in nodes:
        _s = sanitize_topic_part(getattr(_n, "name", "") or "")
        if _s:
            _san_counts[_s] = _san_counts.get(_s, 0) + 1
    _legacy_name_ok = _san_counts.get(sanitize_topic_part(str(identifier).strip()), 0) <= 1
    for node in nodes:
        if node_matches_identifier(node, identifier, allow_legacy_name=_legacy_name_ok):
            return node
    return None


def _compact_exception_text(exc: Exception) -> str:
    """Short, single-line exception text for normal LoxBerry logs."""
    try:
        txt = str(exc).strip()
    except Exception:
        txt = ""
    cls = type(exc).__name__
    return f"{cls}: {txt}" if txt else cls


def _is_known_klf_runtime_error(exc: Exception) -> bool:
    """Known pyvlx/KLF runtime communication errors that should not spam tracebacks in normal logging."""
    txt = _compact_exception_text(exc).lower()
    return (
        isinstance(exc, (PyVLXException, OSError, ConnectionAbortedError, TimeoutError, asyncio.TimeoutError))
        or "unable to send command" in txt
        or "connect call failed" in txt
        or "ssl handshake" in txt
        or "timed out" in txt
        or "timeout" in txt
    )


def _log_known_klf_runtime_failure(message: str, *args, exc: Optional[Exception] = None) -> None:
    """Log compact warnings unless verbose/debug logging is enabled."""
    if CFG.get("verbose", False) and exc is not None:
        logging.exception(message, *args)
    else:
        logging.warning(message, *args)


def recovery_activity_state() -> Optional[str]:
    if RECOVERY_REQUESTED:
        return "requested"
    if RECOVERY_WAITING:
        return "waiting"
    return None


def should_skip_rain_poll_for_recovery() -> bool:
    return _cfg_bool(CFG.get("rain_skip_during_recovery", True), True) and recovery_activity_state() is not None


def get_node_type_for_rain_detection(node) -> Any:
    """Return the most useful pyvlx node type/subtype if available.

    Some pyvlx versions expose NodeTypeWithSubtype on node.node_type, while
    other versions only convert the node to a concrete Python class such as
    Window or RollerShutter and don't keep node_type on the public object.
    """
    for attr in ("node_type", "node_type_with_subtype", "type_with_subtype", "type"):
        try:
            value = getattr(node, attr, None)
        except Exception:
            continue
        if value is not None:
            return value
    return None


def node_type_name_for_log(node) -> str:
    node_type = get_node_type_for_rain_detection(node)
    if node_type is None:
        return ""
    name = getattr(node_type, "name", None)
    return str(name) if name else str(node_type)


def node_may_support_rain(node) -> bool:
    """Return True only for nodes that may actually provide rain information.

    Important: A readable KLF limitation value alone is not enough. Roller
    shutters may return a limitation value such as 0, but that must not be
    published as rain=false/rain_code=0.

    Preferred detection uses pyvlx.const.NodeTypeWithSubtype. If this metadata
    is not exposed by the installed pyvlx version, fall back to the concrete
    pyvlx class. In the tested pyvlx runtime, windows are class Window and
    roller shutters are class RollerShutter.
    """
    node_type = get_node_type_for_rain_detection(node)

    if NodeTypeWithSubtype is not None:
        try:
            if node_type == NodeTypeWithSubtype.WINDOW_OPENER_WITH_RAIN_SENSOR:
                return True
        except Exception:
            pass

    node_type_text = node_type_name_for_log(node).upper()
    if "WINDOW_OPENER_WITH_RAIN_SENSOR" in node_type_text:
        return True
    if "ROLLER_SHUTTER" in node_type_text:
        return False

    class_name = type(node).__name__
    if class_name == "RollerShutter":
        return False
    if class_name == "Window":
        return True

    return False


def clear_retained_rain_topics_for_unsupported_node(node, st: dict) -> None:
    """Clear retained rain topics once for nodes that are not rain-capable.

    This removes stale retained rain/rain_code topics that may have been
    published by older versions before the rain capability filter existed.
    """
    if st.get("rain_topics_cleared_for_unsupported"):
        return
    for suffix in ("rain", "rain_code", "rain_raw_limit"):
        mqtt_publish(build_node_topic(node, suffix), "", qos=1, retain=True)
    st["rain_topics_cleared_for_unsupported"] = True


async def read_rain_state(node) -> tuple[Optional[bool], Optional[int]]:
    """
    Determine rain status indirectly via the opening limit.

    The KLF/pyvlx API can hang for a long time during network/SSL problems.
    Therefore a shorter, configurable timeout is applied around the limitation read.
    """
    node_name = getattr(node, "name", "")

    async def _read_once() -> tuple[Optional[bool], Optional[int]]:
        limitation = None
        raw = None

        if hasattr(node, "get_limitation_min"):
            limitation = await node.get_limitation_min()
            logging.debug("read_rain_state: get_limitation_min() for %s -> %r", node_name, limitation)
            if limitation is not None:
                raw = getattr(limitation, "position_percent", None)
                if raw is None:
                    raw = getattr(limitation, "min_value", None)
        elif hasattr(node, "get_limitation"):
            limitation = await node.get_limitation()
            logging.debug("read_rain_state: get_limitation() for %s -> %r", node_name, limitation)
            if limitation is not None:
                raw = getattr(limitation, "min_value", None)
                if raw is None:
                    raw = getattr(limitation, "position_percent", None)
        else:
            logging.debug("read_rain_state: node %s supports neither get_limitation_min nor get_limitation", node_name)
            return None, None

        logging.debug("read_rain_state: raw limitation for %s -> %r", node_name, raw)
        if raw is None:
            return None, None
        raw_int = normalize_from_device(raw)
        if raw_int is None:
            return None, None
        return (raw_int >= 89), raw_int

    retry_delays = (0.0, 0.6)
    last_exc: Optional[Exception] = None
    try:
        rain_timeout = max(1.0, float(CFG.get("rain_read_timeout", 15.0)))
    except Exception:
        rain_timeout = 15.0

    for attempt, delay in enumerate(retry_delays, start=1):
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            connection_token = capture_klf_connection()
            result = await asyncio.wait_for(_read_once(), timeout=rain_timeout)
            note_klf_runtime_success(f"rain_state:{node_name}", connection_token)
            return result
        except Exception as exc:  # PyVLXException included - single handler
            last_exc = exc
            if _is_known_klf_runtime_error(exc):
                if attempt < len(retry_delays):
                    logging.warning(
                        "read_rain_state transient KLF failure for %s (attempt %s/%s, timeout=%.0fs) - retrying: %s",
                        node_name, attempt, len(retry_delays), rain_timeout, _compact_exception_text(exc),
                    )
                    continue
                logging.warning("read_rain_state failed for %s after retry: %s", node_name, _compact_exception_text(exc))
                note_klf_runtime_failure(exc, f"rain_state:{node_name}")
                return None, None
            _log_known_klf_runtime_failure("read_rain_state failed for %s", node_name, exc=exc)
            note_klf_runtime_failure(exc, f"rain_state:{node_name}")
            return None, None

    if last_exc is not None:
        logging.warning("read_rain_state failed for %s: %s", node_name, _compact_exception_text(last_exc))
        note_klf_runtime_failure(last_exc, f"rain_state:{node_name}")
    return None, None


# ============================================================
# Logging
# ============================================================

# NOTE: there is deliberately no standing config copy next to the log file.
# Credential backups exist only temporarily during an update (preupgrade ->
# postupgrade, removed afterwards); a permanent copy in the log directory
# would be reachable through the LoxBerry Log Viewer by path.


class WatchedRotatingFileHandler(WatchedFileHandler):
    """File handler combining external-rotation safety with size rotation.

    - Like WatchedFileHandler, it reopens the log file when it is renamed /
      deleted externally (LoxBerry log cleanup or logrotate), so log lines
      never vanish into an unlinked inode.
    - Like RotatingFileHandler, it renames the full file to <name>.1 (and
      shifts older backups) once maxBytes is reached, bounding disk usage
      while keeping the recent history on disk next to the main log file.
    """

    def __init__(self, filename, maxBytes=0, backupCount=0, encoding=None, delay=False):
        self.maxBytes = int(maxBytes or 0)
        self.backupCount = int(backupCount or 0)
        super().__init__(filename, mode="a", encoding=encoding, delay=delay)

    def _rotate_files(self):
        base = self.baseFilename
        try:
            if self.backupCount >= 1:
                for i in range(self.backupCount - 1, 0, -1):
                    src = f"{base}.{i}"
                    dst = f"{base}.{i + 1}"
                    if os.path.exists(src):
                        os.replace(src, dst)
                if os.path.exists(base):
                    os.replace(base, f"{base}.1")
            elif os.path.exists(base):
                os.remove(base)
        except OSError:
            try:
                logging.getLogger(__name__).warning("log rotation failed for %s", base, exc_info=True)
            except Exception:
                pass

    def _rescue_deleted_logfile(self):
        """Preserve content if our log file was deleted/replaced externally.

        The open stream still points to the previous inode; its content
        would be lost when the parent handler closes it on reopen. Read it
        back via /proc/self/fd (Linux) and keep it as the newest backup
        (.1, shifting older backups), exactly like a size rotation.
        Best-effort only: every failure is swallowed so logging never breaks.
        """
        if self.stream is None:
            return
        try:
            st_stream = os.fstat(self.stream.fileno())
        except Exception:
            return
        try:
            st_path = os.stat(self.baseFilename)
            if st_path.st_ino == st_stream.st_ino and st_path.st_dev == st_stream.st_dev:
                return
        except FileNotFoundError:
            pass
        except Exception:
            return

        if not os.path.exists("/proc/self/fd"):
            return
        try:
            self.flush()
        except Exception:
            pass
        try:
            # Size snapshot AFTER flush so buffered tail bytes are included.
            size = os.fstat(self.stream.fileno()).st_size
            if size <= 0:
                return
        except Exception:
            return
        try:
            fd = os.open(f"/proc/self/fd/{self.stream.fileno()}", os.O_RDONLY)
        except Exception:
            return
        try:
            if self.backupCount >= 1:
                for i in range(self.backupCount - 1, 0, -1):
                    src = f"{self.baseFilename}.{i}"
                    dst = f"{self.baseFilename}.{i + 1}"
                    if os.path.exists(src):
                        os.replace(src, dst)
                rescue_path = f"{self.baseFilename}.1"
            else:
                rescue_path = self.baseFilename + ".rescued"
            marker = f"# Rescued from externally deleted log file at {datetime.now(timezone.utc).isoformat()}\n".encode("utf-8")
            # Stream copy (no whole-file RAM buffer), created directly 0640.
            out_fd = os.open(rescue_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
            try:
                view = memoryview(marker)
                while view:
                    n_written = os.write(out_fd, view)
                    view = view[n_written:]
                offset = 0
                while offset < size:
                    chunk = os.pread(fd, min(65536, size - offset), offset)
                    if not chunk:
                        break
                    view = memoryview(chunk)
                    while view:
                        n_written = os.write(out_fd, view)
                        view = view[n_written:]
                    offset += len(chunk)
            finally:
                os.close(out_fd)
        except Exception:
            pass
        finally:
            try:
                os.close(fd)
            except Exception:
                pass

    def emit(self, record):
        try:
            if self.stream is not None:
                self._rescue_deleted_logfile()
            if self.stream is not None and self.maxBytes > 0:
                try:
                    st_stream = os.fstat(self.stream.fileno())
                    st_path = os.stat(self.baseFilename)
                    same_file = st_stream.st_ino == st_path.st_ino
                except Exception:
                    same_file = False
                # Only rotate our own current file; if the path now points
                # elsewhere, WatchedFileHandler.emit() below reopens it.
                if same_file and st_stream.st_size >= self.maxBytes:
                    try:
                        self.flush()
                    except Exception:
                        pass
                    try:
                        self.stream.close()
                    except Exception:
                        pass
                    self.stream = None
                    self._statres = None
                    self._rotate_files()
            super().emit(record)
            # Keep the parent's dev/ino cache in sync with the (possibly just
            # rotated/reopened) file, so the next record does not trigger a
            # spurious reopen. No-op on Python versions without _statstream.
            try:
                self._statstream()
            except Exception:
                pass
        except Exception:
            self.handleError(record)


def setup_logging() -> None:
    loglevel = logging.DEBUG if CFG.get("verbose", False) else logging.INFO

    try:
        logdir = os.path.dirname(LOGFILE)
        if logdir and not os.path.isdir(logdir):
            os.makedirs(logdir, exist_ok=True)
    except Exception:
        pass

    try:
        os.umask(0o027)
    except Exception:
        pass

    try:
        handler = WatchedRotatingFileHandler(
            LOGFILE,
            maxBytes=int(CFG.get("log_max_bytes", 5 * 1024 * 1024) or 0),
            backupCount=int(CFG.get("log_backup_count", 5) or 0),
            encoding="utf-8",
            delay=False,
        )
    except Exception as exc:
        print(f"WARNING: cannot open log file {LOGFILE} ({exc}), logging to stderr", file=sys.stderr)
        handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(LOGFORMAT))
    handler.setLevel(loglevel)

    root = logging.getLogger()
    root.setLevel(loglevel)

    for h in list(root.handlers):
        try:
            h.flush()
            h.close()
        except Exception:
            pass
        root.removeHandler(h)

    root.addHandler(handler)

    if CFG.get("verbose", False):
        ch = logging.StreamHandler(sys.stdout)
        ch.setFormatter(logging.Formatter(LOGFORMAT))
        ch.setLevel(loglevel)
        root.addHandler(ch)

    # Tie third-party loggers to the local verbose setting
    for logger_name in ("pyvlx", "asyncio"):
        lib_logger = logging.getLogger(logger_name)
        lib_logger.setLevel(loglevel)

        # Remove handlers attached by libraries
        for h in list(lib_logger.handlers):
            try:
                h.flush()
                h.close()
            except Exception:
                pass
            lib_logger.removeHandler(h)

        lib_logger.propagate = True

    if CFG.get("mqtt_pw") and not _cfg_bool(CFG.get("mqtt_tls", False), False):
        _host = str(CFG.get("mqtt_host", ""))
        if _host not in ("127.0.0.1", "localhost", "::1"):
            logging.warning(
                "MQTT password is transmitted in cleartext (mqtt_tls not enabled, broker %s) - "
                "enable mqtt_tls or use a local broker",
                _host,
            )
    if not os.path.exists(CFG_PATH):
        logging.warning(
            "Config file NOT FOUND: %s - running with built-in defaults (settings may have been lost during an update)",
            CFG_PATH,
        )
    logging.info(
        "KLF host: %s, MQTT broker: %s:%s, root_topic: %s",
        CFG.get("klf_host"), CFG.get("mqtt_host"), CFG.get("mqtt_port"), CFG.get("root_topic"),
    )
    logging.info("Using config file: %s", CFG_PATH)
    logging.info("Verbose logging: %s", "on" if CFG.get("verbose", False) else "off")
    logging.info(
        "External recovery config: enabled=%s threshold=%s cooldown=%.0fs grace=%.0fs topic=%s trigger_states=%s",
        _cfg_bool(CFG.get("external_recovery_enabled", False), False),
        CFG.get("external_recovery_threshold"),
        float(CFG.get("external_recovery_cooldown", 0)),
        float(CFG.get("external_recovery_grace", 0)),
        CFG.get("external_recovery_topic"),
        ("klf_connection_refused", "klf_disconnected", "klf_unreachable"),
    )


setup_logging()
apply_pyvlx_patch()
logging.info("Starting vlx2mqtt_rebuild")

# ============================================================
# Global runtime data
# ============================================================
mqtt_connected = False
PUBLISH_QUEUE = []
NODE_STATE = {}
pyvlx = None
LAST_KLF_ERROR = None
LAST_KLF_OK_TS = None
KLF_RECONNECT_IN = None
KLF_STATE = "starting"
SERVICE_STATE = "starting"
SERVICE_DETAIL = None
KLF_REFUSED_COUNT = 0
# Recovery trigger states: count repeated KLF API failures that may be fixed by a power cycle.
# Kept as KLF_REFUSED_COUNT for MQTT/backward compatibility.
KLF_RECOVERY_TRIGGER_STATES = (
    "klf_connection_refused",
    "klf_disconnected",
    "klf_unreachable",
)
LAST_EXTERNAL_RECOVERY_TS = None
WAIT_UNTIL_AFTER_RECOVERY = None
RECOVERY_REQUESTED = False
RECOVERY_REASON = None
RECOVERY_WAITING = False
RECOVERY_WAITING_REASON = None
RECOVERY_WAITING_UNTIL = None
MAIN_LOOP = None
SHUTDOWN_REQUESTED = False
BRIDGE_COMMAND_TASKS = set()
KLF_SESSION_ACTIVE = False
LAST_PUBLISHED = {}
STATE_LOCK = threading.RLock()
MQTT_LOCK = threading.RLock()
RECONNECT_EVENT = None
LAST_PUBLISH_INFO = None
LAST_LOGGED_STATUS_DETAIL = None
_TOPIC_ID_MAP_CACHE = {"sig": None, "map": {}}
_TOPIC_MAP_LOCK = threading.Lock()

# ============================================================
# MQTT
# ============================================================
def _one_line(value: Any, limit: int = 200) -> str:
    """Single-line, length-capped text for logs/topics (log-injection safe)."""
    txt = " ".join(str(value if value is not None else "").splitlines())
    return txt[:limit]


def _create_mqtt_client():
    client_id = f"vlx2mqtt_{os.getpid()}"
    cbv = getattr(mqtt, "CallbackAPIVersion", None)
    if cbv is None:
        # paho-mqtt 1.x: legacy constructor, v1 callback signatures.
        return mqtt.Client(client_id=client_id, clean_session=True)
    try:
        _major = int(str(getattr(mqtt, "__version__", "2") or "2").split(".")[0])
    except Exception:
        _major = 2
    if _major >= 3:
        return mqtt.Client(
            client_id=client_id,
            callback_api_version=cbv.VERSION2,
            clean_start=True,
        )
    return mqtt.Client(
        client_id=client_id,
        callback_api_version=cbv.VERSION2,
        clean_session=True,
    )


mqttc = _create_mqtt_client()
if CFG["mqtt_user"]:
    mqttc.username_pw_set(CFG["mqtt_user"], CFG["mqtt_pw"])

if _cfg_bool(CFG.get("mqtt_tls", False), False):
    try:
        mqttc.tls_set(
            ca_certs=CFG.get("mqtt_tls_cafile") or None,
            certfile=CFG.get("mqtt_tls_certfile") or None,
            keyfile=CFG.get("mqtt_tls_keyfile") or None,
        )
        if _cfg_bool(CFG.get("mqtt_tls_insecure", False), False):
            mqttc.tls_insecure_set(True)
    except Exception:
        logging.exception("Failed to configure MQTT TLS - refusing to fall back to plaintext")
        raise

mqttc.will_set(
    f"{CFG['root_topic']}/service_status",
    payload="lost",
    qos=1,
    retain=True,
)


def mqtt_publish(topic: str, payload: Any, qos: int = 1, retain: bool = True):
    global PUBLISH_QUEUE, mqtt_connected, LAST_PUBLISH_INFO
    payload_str = "" if payload is None else str(payload)

    with MQTT_LOCK:
        try:
            if mqtt_connected:
                info = mqttc.publish(topic, payload_str, qos=qos, retain=retain)
                LAST_PUBLISH_INFO = info
                if getattr(info, "rc", 0):
                    # paho accepted the call but did NOT send (e.g. connection
                    # lost concurrently): queue for the reconnect flush. The
                    # dedup record by publish_if_changed is then correct -
                    # the queued copy guarantees eventual delivery, unlike a
                    # silently dropped publish (stale retained value).
                    if retain:
                        PUBLISH_QUEUE = [item for item in PUBLISH_QUEUE if item[0] != topic]
                    if len(PUBLISH_QUEUE) > 200:
                        PUBLISH_QUEUE.pop(0)
                    PUBLISH_QUEUE.append((topic, payload_str, qos, retain))
                    if CFG.get("verbose", False):
                        logging.debug("mqtt_publish rc=%s - queued topic=%s", getattr(info, "rc", "?"), topic)
                    return True
                if CFG.get("verbose", False):
                    logging.debug("mqtt_publish sent topic=%s payload=%s", topic, payload_str)
                return True
            else:
                if retain:
                    PUBLISH_QUEUE = [item for item in PUBLISH_QUEUE if item[0] != topic]

                if len(PUBLISH_QUEUE) > 200:
                    PUBLISH_QUEUE.pop(0)

                PUBLISH_QUEUE.append((topic, payload_str, qos, retain))

                if CFG.get("verbose", False):
                    logging.debug(
                        "mqtt_publish queued topic=%s payload=%s queue_len=%d",
                        topic, payload_str, len(PUBLISH_QUEUE)
                    )
                return True

        except Exception:
            logging.exception("mqtt_publish failed")

            if retain:
                PUBLISH_QUEUE = [item for item in PUBLISH_QUEUE if item[0] != topic]

            if len(PUBLISH_QUEUE) > 200:
                PUBLISH_QUEUE.pop(0)

            PUBLISH_QUEUE.append((topic, payload_str, qos, retain))
            return True


def classify_klf_error(exc: Exception) -> tuple[str, str]:
    """
    Assign a clear status to KLF connection/authentication errors.
        (klf_state, klf_error_text)
    """
    txt = ""

    try:
        desc = getattr(exc, "description", None)
        if desc:
            txt = str(desc).strip()
    except Exception:
        pass

    if not txt:
        try:
            txt = str(exc).strip()
        except Exception:
            txt = ""

    if not txt:
        try:
            txt = repr(exc).strip()
        except Exception:
            txt = ""

    if not txt:
        txt = "unknown klf error"

    txt_u = txt.upper()

    if (
        "FAILED TO AUTHENTICATE" in txt_u
        or "AUTHENTICATE" in txt_u
        or "PASSWORD" in txt_u
        or "PASSWORDENTERCONFIRMATIONSTATUS.AUTHENTICATIONFAILED" in txt_u
        or "LOGIN TO KLF 200 FAILED" in txt_u
        or "CHECK CREDENTIALS" in txt_u
        or "CREDENTIAL" in txt_u
    ):
        return "klf_auth_failed", txt

    if (
        "ERRNO 111" in txt_u
        or "CONNECTION REFUSED" in txt_u
        or "CONNECT CALL FAILED" in txt_u
    ):
        return "klf_connection_refused", txt

    if (
        "TIMED OUT" in txt_u
        or "ETIMEDOUT" in txt_u
        or "NAME OR SERVICE NOT KNOWN" in txt_u
        or "TEMPORARY FAILURE IN NAME RESOLUTION" in txt_u
        or "NO ROUTE TO HOST" in txt_u
        or "NETWORK IS UNREACHABLE" in txt_u
        or "HOST UNREACHABLE" in txt_u
    ):
        return "klf_unreachable", txt

    return "klf_disconnected", txt


def mqtt_publish_if_changed(topic: str, payload: Any, qos: int = 1, retain: bool = True):
    """Publish only when a value changes. The dedup entry is recorded only
    after the publish has been accepted, so lost publishes are retried."""
    payload_str = "" if payload is None else str(payload)
    with MQTT_LOCK:
        if LAST_PUBLISHED.get(topic) == payload_str:
            return True
        ok = mqtt_publish(topic, payload_str, qos=qos, retain=retain)
        if ok:
            LAST_PUBLISHED[topic] = payload_str
        return ok


def compute_status_detail() -> str:
    """Stable Detail Status for Loxone / Diagnostics."""
    if SERVICE_STATE != "running":
        return f"service_{SERVICE_STATE}"
    return KLF_STATE


def compute_overall_status() -> str:
    """
    Simple Loxone status: ok / error
    """
    if SERVICE_STATE == "stopped":
        return "stopped"

    if SERVICE_STATE == "running" and KLF_STATE == "klf_connected":
        return "ok"

    return "error"


def submit_coro_from_thread(coro, description: str = ""):
    """
    Schedules a coroutine thread-safely on the main asyncio loop.
    """
    global MAIN_LOOP

    if SHUTDOWN_REQUESTED or MAIN_LOOP is None or MAIN_LOOP.is_closed():
        logging.error(
            "submit_coro_from_thread: no running MAIN_LOOP for %s",
            description or coro,
        )
        try:
            coro.close()
        except Exception:
            pass
        return None

    async def _run_on_main_loop():
        task = asyncio.current_task()
        BRIDGE_COMMAND_TASKS.add(task)
        try:
            if SHUTDOWN_REQUESTED:
                coro.close()
                raise asyncio.CancelledError
            connection_token = capture_klf_connection()
            result = await coro
            cmd, label = _parse_description(description)
            if cmd in ("OPEN", "CLOSE", "STOP"):
                note_klf_runtime_success(f"command:{label}:{cmd}", connection_token)
            return result
        finally:
            BRIDGE_COMMAND_TASKS.discard(task)


    def _parse_description(desc: str):
        """
        Parses descriptions like:
          open:Window_left; close:Window_right;
          stop:Window_left; finalize_stop:Window_left
        into (cmd, label).
        """
        txt = str(desc or "").strip()
        if ":" not in txt:
            return txt.upper(), ""

        cmd, label = txt.split(":", 1)
        return cmd.strip().upper(), label.strip()

    def _compact_error_from_description(desc: str) -> str:
        """
        Converts internal descriptions into concise log texts for `verbose=0`.
        """
        cmd, label = _parse_description(desc)

        if cmd == "OPEN":
            return f"{label} command failed: OPEN"
        if cmd == "CLOSE":
            return f"{label} command failed: CLOSE"
        if cmd == "STOP":
            return f"{label} command failed: STOP"
        if cmd == "FINALIZE_STOP":
            return f"{label} STOP finalizer failed"

        return f"Coroutine failed: {desc or coro}"

    def _compact_success_from_description(desc: str) -> Optional[str]:
        """
        Returns a compact success message for simple operation logs.
        """
        cmd, label = _parse_description(desc)

        if cmd == "OPEN":
            return f"{label} command ok: OPEN"
        if cmd == "CLOSE":
            return f"{label} command ok: CLOSE"
        if cmd == "STOP":
            return f"{label} command ok: STOP"

        return None

    def _done_callback(fut):
        try:
            fut.result()
            cmd, label = _parse_description(description)

            if not CFG.get("verbose", False):
                success_msg = _compact_success_from_description(description)
                if success_msg:
                    logging.info(success_msg)

        except (asyncio.CancelledError, concurrent.futures.CancelledError):
            return

        except Exception as exc:
            cmd, label = _parse_description(description)
            if cmd in ("OPEN", "CLOSE", "STOP", "FINALIZE_STOP"):
                note_klf_runtime_failure(exc, f"command:{label}:{cmd}")

            if CFG.get("verbose", False):
                logging.exception("Coroutine failed: %s", description or coro)
            else:
                logging.error(_compact_error_from_description(description))

    future = asyncio.run_coroutine_threadsafe(_run_on_main_loop(), MAIN_LOOP)
    future.add_done_callback(_done_callback)
    return future


# NOTE: an earlier duplicate set of publish_* functions was removed here;
# the live (code-aware) versions are defined further below.


# (duplicate publish_bridge_status removed - live version below)

# (duplicate publish_recovery_status removed - live version below)


# ============================================================
# Numeric status codes for Loxone / MQTT gateways
# ============================================================
# Existing readable text topics are kept. The additional *_code topics are
# intended for Loxone Config and other consumers that prefer numeric values.

STATUS_CODE_MAP = {
    "ok": 1,
    "error": 0,
}

KLF_STATUS_CODE_MAP = {
    "klf_connected": 1,
    "klf_connecting": 2,
    "klf_disconnected": 3,
    "klf_unreachable": 4,
    "klf_connection_refused": 5,
    "klf_auth_failed": 6,
    "klf_error": 7,
    "starting": 8,
    "unknown": 99,
}

SERVICE_STATUS_CODE_MAP = {
    "running": 1,
    "starting": 2,
    "stopped": 0,
    "stopping": 0,
    "lost": 0,
    "error": 0,
    "unknown": 99,
    "service_running": 1,
    "service_starting": 2,
    "service_stopped": 0,
    "service_stopping": 0,
    "service_lost": 0,
    "service_error": 0,
}

RECOVERY_STATUS_CODE_MAP = {
    "idle": 0,
    "requested": 1,
    "waiting": 2,
}

RECOVERY_REASON_CODE_MAP = {
    "": 0,
    "none": 0,
    "klf_connected": 1,
    "klf_connecting": 2,
    "klf_disconnected": 3,
    "klf_unreachable": 4,
    "klf_connection_refused": 5,
    "klf_auth_failed": 6,
    "klf_error": 7,
    "preventive_recovery": 10,
    "preventive_interval": 10,
    "unknown": 99,
}


def state_code(value: Any, mapping: dict, default: int = 99) -> int:
    key = str(value or "").strip().lower()
    return int(mapping.get(key, default))


def mqtt_publish_state_with_code(topic: str, value: Any, mapping: dict, default: int = 99):
    mqtt_publish_if_changed(topic, value, qos=1, retain=True)
    mqtt_publish_if_changed(f"{topic}_code", state_code(value, mapping, default), qos=1, retain=True)


# Override the original publisher functions with code-aware versions.
def publish_service_status():
    """Publish Python service state including numeric code topic."""
    try:
        mqtt_publish_state_with_code(
            f"{CFG['root_topic']}/service_status",
            SERVICE_STATE,
            SERVICE_STATUS_CODE_MAP,
            default=99,
        )
        mqtt_publish_if_changed(
            f"{CFG['root_topic']}/service_detail",
            "" if SERVICE_DETAIL is None else str(SERVICE_DETAIL),
            qos=1,
            retain=True,
        )
    except Exception:
        logging.exception("publish_service_status failed")


def publish_bridge_status():
    """Publish bridge status including numeric *_code topics."""
    global LAST_LOGGED_STATUS_DETAIL
    try:
        overall_status = compute_overall_status()
        detail_status = compute_status_detail()
        live_status = KLF_STATE
        detail_map = {**KLF_STATUS_CODE_MAP, **SERVICE_STATUS_CODE_MAP}

        # Log status transitions once (also the first status after startup),
        # so connection state changes are traceable in the log file.
        with MQTT_LOCK:
            _prev_logged_detail = LAST_LOGGED_STATUS_DETAIL
            LAST_LOGGED_STATUS_DETAIL = detail_status
        if _prev_logged_detail != detail_status:
            logging.info(
                "status changed: detail=%s live=%s service=%s mqtt_connected=%s",
                detail_status, live_status, SERVICE_STATE, mqtt_connected,
            )

        mqtt_publish_state_with_code(
            f"{CFG['root_topic']}/status",
            overall_status,
            STATUS_CODE_MAP,
            default=0,
        )
        mqtt_publish_state_with_code(
            f"{CFG['root_topic']}/status_detail",
            detail_status,
            detail_map,
            default=99,
        )
        mqtt_publish_state_with_code(
            f"{CFG['root_topic']}/status_live",
            live_status,
            KLF_STATUS_CODE_MAP,
            default=99,
        )

        error_text = ""
        if LAST_KLF_ERROR:
            error_text = _one_line(LAST_KLF_ERROR)
        elif SERVICE_DETAIL:
            error_text = _one_line(SERVICE_DETAIL)
        mqtt_publish_if_changed(
            f"{CFG['root_topic']}/error_text",
            error_text,
            qos=1,
            retain=True,
        )

        health = {
            "status": overall_status,
            "status_code": state_code(overall_status, STATUS_CODE_MAP, 0),
            "status_detail": detail_status,
            "status_detail_code": state_code(detail_status, detail_map, 99),
            "status_live": live_status,
            "status_live_code": state_code(live_status, KLF_STATUS_CODE_MAP, 99),
            "service_state": SERVICE_STATE,
            "service_status_code": state_code(SERVICE_STATE, SERVICE_STATUS_CODE_MAP, 99),
            "service_detail": SERVICE_DETAIL,
            "klf_state": KLF_STATE,
            "last_klf_error": LAST_KLF_ERROR,
            "last_klf_ok_ts": LAST_KLF_OK_TS,
            "klf_reconnect_in": KLF_RECONNECT_IN,
            "recovery_requested": RECOVERY_REQUESTED,
            "recovery_waiting": RECOVERY_WAITING,
            "recovery_waiting_until": RECOVERY_WAITING_UNTIL,
            "recovery_reason": RECOVERY_REASON if RECOVERY_REQUESTED else (RECOVERY_WAITING_REASON if RECOVERY_WAITING else None),
            "recovery_reason_code": state_code(
                RECOVERY_REASON if RECOVERY_REQUESTED else (RECOVERY_WAITING_REASON if RECOVERY_WAITING else "none"),
                RECOVERY_REASON_CODE_MAP,
                99,
            ),
            "recovery_powercycle_required_code": 1 if RECOVERY_REQUESTED else 0,
            "failure_count": KLF_REFUSED_COUNT,
            "pyvlx_patch_failed": PYVLX_PATCH_FAILED,
            "ts": datetime.now(timezone.utc).isoformat(),
        }
        mqtt_publish_if_changed(
            f"{CFG['root_topic']}/health",
            json.dumps(health, sort_keys=True, default=str),
            qos=1,
            retain=True,
        )
    except Exception:
        logging.exception("publish_bridge_status failed")


def publish_recovery_status():
    """Publish external recovery state including numeric code topics."""
    try:
        publish_api_powercycle_status()
        if RECOVERY_REQUESTED:
            recovery_reason = "none" if RECOVERY_REASON is None else str(RECOVERY_REASON)
            recovery_state = "requested"
        elif RECOVERY_WAITING:
            recovery_reason = "none" if RECOVERY_WAITING_REASON is None else str(RECOVERY_WAITING_REASON)
            recovery_state = "waiting"
        else:
            recovery_reason = "none"
            recovery_state = "idle"

        mqtt_publish_if_changed(
            CFG["external_recovery_topic"],
            "true" if RECOVERY_REQUESTED else "false",
            qos=1,
            retain=True,
        )
        _rec_topic = str(CFG["external_recovery_topic"])
        _rec_code_topic = _rec_topic if _rec_topic.endswith("_code") else f"{_rec_topic}_code"
        mqtt_publish_if_changed(
            _rec_code_topic,
            1 if RECOVERY_REQUESTED else 0,
            qos=1,
            retain=True,
        )
        mqtt_publish_state_with_code(
            f"{CFG['root_topic']}/recovery/reason",
            recovery_reason,
            RECOVERY_REASON_CODE_MAP,
            default=99,
        )
        mqtt_publish_if_changed(
            f"{CFG['root_topic']}/recovery/failure_count",
            KLF_REFUSED_COUNT,
            qos=1,
            retain=True,
        )
        mqtt_publish_state_with_code(
            f"{CFG['root_topic']}/recovery/state",
            recovery_state,
            RECOVERY_STATUS_CODE_MAP,
            default=99,
        )
    except Exception:
        logging.exception("publish_recovery_status failed")


def publish_node_metadata():
    """
    Publishes the name <-> node_id mapping as retained topics for debugging.
    """
    try:
        _all_nodes = [n for n in getattr(pyvlx, "nodes", []) if isinstance(n, OpeningDevice)]
        _name_counts = {}
        for _n in _all_nodes:
            _sn = sanitize_topic_part(getattr(_n, "name", "") or "")
            if _sn:
                _name_counts[_sn] = _name_counts.get(_sn, 0) + 1

        for node in _all_nodes:
            node_id = getattr(node, "node_id", None)
            node_name = getattr(node, "name", "")

            if node_id is None:
                continue

            mqtt_publish_if_changed(
                f"{CFG['root_topic']}/{node_id}/name",
                node_name,
                qos=1,
                retain=True,
            )

            mqtt_publish_if_changed(
                f"{CFG['root_topic']}/{node_id}/node_id",
                node_id,
                qos=1,
                retain=True,
            )

            _sname = sanitize_topic_part(node_name)
            if _sname and _name_counts.get(_sname, 0) == 1:
                mqtt_publish_if_changed(
                    f"{CFG['root_topic']}/name_map/{_sname}",
                    node_id,
                    qos=1,
                    retain=True,
                )
            elif _sname:
                logging.warning(
                    "publish_node_metadata: sanitized name %s is ambiguous (%d nodes) - name_map entry suppressed, topic id falls back to node_id",
                    _sname,
                    _name_counts.get(_sname, 0),
                )

    except Exception:
        logging.exception("publish_node_metadata failed")


def request_external_recovery(reason: str):
    """
    Requests an external recovery (typically: Loxone turns the smart plug off/on).
    """
    global RECOVERY_REQUESTED, RECOVERY_REASON, LAST_EXTERNAL_RECOVERY_TS, WAIT_UNTIL_AFTER_RECOVERY, SERVICE_DETAIL
    global RECOVERY_WAITING, RECOVERY_WAITING_REASON, RECOVERY_WAITING_UNTIL

    if (CFG.get("api_powercycle_enabled", False) and KLF_RECOVERY.ever_connected
            and KLF_SESSION_ACTIVE and not KLF_RECOVERY.api_attempted
            and reason in KLF_RECOVERY_TRIGGER_STATES):
        request_klf_reconnect("API recovery before external escalation")
        set_external_recovery_waiting(reason, _external_recovery_cooldown_remaining(), "API recovery")
        return

    if api_recovery_has_priority():
        logging.info("External recovery deferred: API recovery has priority (reason=%s)", reason)
        set_external_recovery_waiting(reason, _external_recovery_cooldown_remaining(), "API recovery")
        return

    KLF_RECOVERY.cancel_pending_api_recovery()
    if pyvlx is not None:
        pyvlx.cancel_pending_api_recovery()
    RECOVERY_NOTICES.stage("external")

    now = time.time()
    RECOVERY_WAITING = False
    RECOVERY_WAITING_REASON = None
    RECOVERY_WAITING_UNTIL = None
    RECOVERY_REQUESTED = True
    RECOVERY_REASON = reason
    LAST_EXTERNAL_RECOVERY_TS = now
    WAIT_UNTIL_AFTER_RECOVERY = now + float(CFG["external_recovery_grace"])

    SERVICE_DETAIL = f"external recovery requested: {reason}"
    logging.warning(
        "External recovery requested: topic=%s payload=true reason=%s grace=%.0fs mqtt_connected=%s",
        CFG["external_recovery_topic"],
        reason,
        float(CFG["external_recovery_grace"]),
        mqtt_connected,
    )
    publish_service_status()
    publish_bridge_status()
    publish_recovery_status()


def clear_external_recovery(clear_reason: str = ""):
    """
    Resets the external recovery status and republishes all related retained topics.
    """
    global RECOVERY_REQUESTED, RECOVERY_REASON, WAIT_UNTIL_AFTER_RECOVERY, SERVICE_DETAIL
    global RECOVERY_WAITING, RECOVERY_WAITING_REASON, RECOVERY_WAITING_UNTIL

    previous_reason = RECOVERY_REASON or RECOVERY_WAITING_REASON
    RECOVERY_REQUESTED = False
    RECOVERY_REASON = None
    RECOVERY_WAITING = False
    RECOVERY_WAITING_REASON = None
    RECOVERY_WAITING_UNTIL = None
    WAIT_UNTIL_AFTER_RECOVERY = None

    # Clear the service detail that was set by request_external_recovery().
    if SERVICE_DETAIL and (str(SERVICE_DETAIL).startswith("external recovery requested:") or str(SERVICE_DETAIL).startswith("external recovery waiting:")):
        SERVICE_DETAIL = None

    logging.ok(
        "External recovery cleared: previous_reason=%s%s",
        previous_reason,
        f" ({clear_reason})" if clear_reason else "",
    )
    publish_recovery_status()
    publish_service_status()
    publish_bridge_status()


KLF_RECOVERY = RecoveryState()
API_POWERCYCLE_STATE = "idle" if CFG["api_powercycle_enabled"] else "disabled"
API_POWERCYCLE_DETAIL = ""
API_POWERCYCLE_HISTORY_PATH = "/opt/loxberry/data/plugins/vlx2mqtt/api_powercycle.json"
API_POWERCYCLE_HISTORY = {
    "last_request_at": "none", "last_completed_at": "none",
    "last_result": "none", "completed_count": 0,
}
try:
    with open(API_POWERCYCLE_HISTORY_PATH, encoding="utf-8") as history_file:
        saved_history = json.load(history_file)
    for history_key in ("last_request_at", "last_completed_at", "last_result"):
        if isinstance(saved_history.get(history_key), str):
            API_POWERCYCLE_HISTORY[history_key] = saved_history[history_key]
    API_POWERCYCLE_HISTORY["completed_count"] = max(0, int(saved_history.get("completed_count", 0)))
except FileNotFoundError:
    pass
except (OSError, ValueError, TypeError, AttributeError):
    logging.warning("Could not load API power-cycle history")


def external_recovery_grace_active():
    return (RECOVERY_REQUESTED and WAIT_UNTIL_AFTER_RECOVERY is not None
            and time.time() < WAIT_UNTIL_AFTER_RECOVERY)


def request_klf_reconnect(reason: str = ""):
    """Ask the main session supervisor to rebuild the KLF connection."""
    ev = RECONNECT_EVENT
    if not KLF_SESSION_ACTIVE or ev is None:
        return
    if not ev.is_set():
        logging.warning("KLF reconnect requested: %s", reason or "unspecified")
        ev.set()


def note_klf_runtime_success(context: str = "", connection_token=None, *, authenticated=False):
    """Marks a successful runtime KLF operation."""
    global KLF_STATE, LAST_KLF_ERROR, LAST_KLF_OK_TS, KLF_REFUSED_COUNT, SERVICE_DETAIL
    global RECOVERY_WAITING, RECOVERY_WAITING_REASON, RECOVERY_WAITING_UNTIL

    if (api_powercycle_active()
            or (RECONNECT_EVENT is not None and RECONNECT_EVENT.is_set())
            or (RECOVERY_REQUESTED and (not authenticated or external_recovery_grace_active()))
            or not klf_connection_is_current(connection_token, allow_recovering=authenticated)):
        return False
    changed = False
    if KLF_STATE != "klf_connected":
        KLF_STATE = "klf_connected"
        changed = True
    if LAST_KLF_ERROR is not None:
        LAST_KLF_ERROR = None
        changed = True
    if KLF_REFUSED_COUNT:
        KLF_REFUSED_COUNT = 0
        changed = True
    if RECOVERY_WAITING:
        RECOVERY_WAITING = False
        RECOVERY_WAITING_REASON = None
        RECOVERY_WAITING_UNTIL = None
        changed = True
    if SERVICE_DETAIL and (str(SERVICE_DETAIL).startswith("KLF runtime failure") or str(SERVICE_DETAIL).startswith("external recovery waiting:")):
        SERVICE_DETAIL = None
        changed = True

    LAST_KLF_OK_TS = datetime.now(timezone.utc).isoformat()
    KLF_RECOVERY.api_attempted = False
    if not external_recovery_grace_active():
        RECOVERY_NOTICES.success()
    if changed:
        if CFG.get("verbose", False):
            logging.debug("KLF runtime success: context=%s", context)
        publish_recovery_status()
        publish_service_status()
        publish_bridge_status()

    return True


def _runtime_failure_weight(context: str) -> int:
    txt = str(context or "").lower()
    try:
        if txt.startswith("command:"):
            return max(1, int(float(CFG.get("runtime_recovery_command_weight", 2))))
        if txt.startswith("rain_state:"):
            return max(1, int(float(CFG.get("runtime_recovery_rain_weight", 1))))
    except Exception:
        pass
    return 1


def _external_recovery_cooldown_remaining() -> float:
    if LAST_EXTERNAL_RECOVERY_TS is None:
        return 0.0
    try:
        remaining = (float(LAST_EXTERNAL_RECOVERY_TS) + float(CFG["external_recovery_cooldown"])) - time.time()
    except Exception:
        return 0.0
    return max(0.0, remaining)


def set_external_recovery_waiting(reason: str, remaining_s: float, context: str = ""):
    global RECOVERY_WAITING, RECOVERY_WAITING_REASON, RECOVERY_WAITING_UNTIL, SERVICE_DETAIL
    remaining_s = max(1.0, float(remaining_s))
    if not RECOVERY_WAITING:
        logging.warning("External recovery threshold reached but cooldown is active: waiting %.0fs before request (reason=%s context=%s)", remaining_s, reason, context)
    elif CFG.get("verbose", False):
        logging.debug("External recovery waiting still active: remaining=%.0fs reason=%s context=%s", remaining_s, reason, context)
    RECOVERY_WAITING = True
    RECOVERY_WAITING_REASON = reason
    RECOVERY_WAITING_UNTIL = time.time() + remaining_s
    SERVICE_DETAIL = f"external recovery waiting: {reason} ({remaining_s:.0f}s cooldown)"
    publish_recovery_status()
    publish_service_status()
    publish_bridge_status()


def note_klf_runtime_failure(exc: Exception, context: str = "runtime"):
    global LAST_KLF_ERROR, KLF_STATE, KLF_REFUSED_COUNT, SERVICE_STATE, SERVICE_DETAIL
    if api_powercycle_active() or "command not sent" in str(exc):
        return
    RECOVERY_NOTICES.begin()
    klf_state, err_text = classify_klf_error(exc)
    # Keep klf_auth_failed (wrong password) etc. as-is: a power-cycle cannot
    # fix credentials, and such states must not count toward recovery.
    KLF_STATE = klf_state
    LAST_KLF_ERROR = err_text
    SERVICE_STATE = "running"
    SERVICE_DETAIL = f"KLF runtime failure: {context}"

    if klf_state not in KLF_RECOVERY_TRIGGER_STATES:
        logging.warning(
            "KLF runtime failure not counted toward recovery: context=%s state=%s error=%s",
            context, klf_state, err_text,
        )
        publish_recovery_status()
        publish_service_status()
        publish_bridge_status()
        return

    if RECOVERY_REQUESTED or RECOVERY_WAITING:
        if CFG.get("verbose", False):
            logging.debug("KLF runtime failure ignored because external recovery is already requested/waiting: context=%s state=%s error=%s", context, klf_state, err_text)
        publish_recovery_status()
        publish_service_status()
        publish_bridge_status()
        return

    weight = _runtime_failure_weight(context)
    KLF_REFUSED_COUNT += weight
    logging.warning("KLF runtime failure counted: context=%s state=%s count=%d threshold=%s weight=%d error=%s", context, klf_state, KLF_REFUSED_COUNT, CFG["external_recovery_threshold"], weight, err_text)
    publish_recovery_status()

    recovery_enabled = _cfg_bool(CFG.get("external_recovery_enabled", False), False)
    recovery_threshold = int(CFG["external_recovery_threshold"])
    cooldown_remaining = _external_recovery_cooldown_remaining()
    if KLF_REFUSED_COUNT >= recovery_threshold:
        if not recovery_enabled:
            logging.warning("Recovery threshold reached but external recovery is disabled: count=%d threshold=%d last=%s topic=%s context=%s", KLF_REFUSED_COUNT, recovery_threshold, klf_state, CFG["external_recovery_topic"], context)
            request_klf_reconnect(klf_state)
        elif cooldown_remaining > 0:
            set_external_recovery_waiting(klf_state, cooldown_remaining, context)
        else:
            logging.warning("Requesting external recovery after %d weighted KLF runtime failures (last=%s context=%s)", KLF_REFUSED_COUNT, klf_state, context)
            request_external_recovery(klf_state)

    record_recovery_failure()
    publish_service_status()
    publish_bridge_status()


def any_node_moving() -> bool:
    for st in list(NODE_STATE.values()):
        if st.get("moving"):
            return True
    return False


def mqtt_on_connect(client, userdata, flags, rc, *args, **kwargs):
    # paho v1 passes rc as int, v2 (VERSION2) as ReasonCode object.
    # IMPORTANT: every callback must accept the exact arity paho calls it
    # with - a TypeError inside a callback kills the paho network loop
    # thread, after which publish() still returns rc=0 but nothing reaches
    # the broker anymore (stale retained status forever).
    global mqtt_connected
    rc_value = getattr(rc, "value", rc)

    if rc_value != 0:
        mqtt_connected = False
        logging.warning("MQTT connect failed rc=%s", rc)
        return

    logging.ok("MQTT connected rc=%s", rc)

    with MQTT_LOCK:
        try:
            sub_topic = f"{CFG['root_topic']}/+/set"
            client.subscribe(sub_topic)
            logging.debug("MQTT subscribed to %s", sub_topic)
        except Exception:
            logging.exception("subscribe failed")

        # Flush the offline queue BEFORE marking connected, so newer direct
        # publishes can never overtake still-queued older retained values.
        while PUBLISH_QUEUE:
            topic, payload, qos, retain = PUBLISH_QUEUE.pop(0)
            try:
                _info = client.publish(topic, payload, qos=qos, retain=retain)
                if getattr(_info, "rc", 0):
                    # Not sent despite no exception: put it back at the head
                    # of the queue instead of silently dropping it.
                    PUBLISH_QUEUE.insert(0, (topic, payload, qos, retain))
                    logging.warning("publish queue flush rc=%s - requeued topic=%s", getattr(_info, "rc", "?"), topic)
                    break
                if CFG.get("verbose", False):
                    logging.debug("mqtt_publish flushed topic=%s payload=%s", topic, payload)
            except Exception:
                logging.exception("publish queue flush failed")
                PUBLISH_QUEUE.insert(0, (topic, payload, qos, retain))
                break

        mqtt_connected = True

    # Force republication of retained status topics on (re)connect: the
    # dedup memory may claim values the broker never received (lost publish
    # while disconnected), which would leave e.g. a stale "klf_connecting"
    # retained on the broker forever.
    with MQTT_LOCK:
        LAST_PUBLISHED.clear()

    publish_service_status()
    publish_bridge_status()
    publish_recovery_status()


def mqtt_on_disconnect(client, userdata, *args, **kwargs):
    # v1: (client, userdata, rc); v2: (client, userdata, flags, reason_code, properties)
    global mqtt_connected
    mqtt_connected = False
    logging.warning("MQTT disconnected args=%s", args[:2])


def mqtt_on_message(client, userdata, msg):
    # Serialize shared NODE_STATE against the asyncio loop thread.
    with STATE_LOCK:
        _mqtt_on_message_locked(client, userdata, msg)


def _mqtt_on_message_locked(client, userdata, msg):
    try:
        payload = msg.payload.decode().strip()
    except Exception:
        payload = str(msg.payload)

    topic = str(msg.topic).strip()
    root = str(CFG["root_topic"]).strip()

    if not topic.startswith(root + "/"):
        return

    if not topic.endswith("/set"):
        return

    logging.info("MQTT set received topic=%s payload=%s", _one_line(topic), _one_line(payload))

    rel = topic[len(root) + 1:]
    parts = rel.split("/")

    if len(parts) < 2 or parts[-1] != "set":
        logging.warning("Ignoring unsupported command topic: %s", topic)
        return

    identifier = "/".join(parts[:-1]).strip()
    node = find_node_by_identifier(identifier)
    if node is None:
        logging.warning(
            "No matching node found for topic identifier '%s' (topic=%s)",
            identifier,
            topic,
        )
        return

    stkey = get_node_state_key(node)
    st = NODE_STATE.setdefault(stkey, {})
    st["node_name"] = getattr(node, "name", "")
    st["node_id"] = getattr(node, "node_id", None)
    st["topic_id"] = get_node_topic_id(node)

    node_label = st.get("topic_id") or getattr(node, "name", "") or stkey
    value_u = payload.strip().upper()

    try:
        if value_u in ("UP", "OPEN"):
            st["command_ts"] = time.time()
            st["pending_target"] = 0
            st["stop_in_progress"] = False

            old_task = st.get("stop_finalize_task")
            if old_task:
                try:
                    old_task.cancel()
                except Exception:
                    pass
            st["stop_finalize_task"] = None
            st["stop_request_pos"] = None
            st["stop_position_changed"] = False

            if not st.get("moving", False):
                st["moving"] = True
                mqtt_publish_if_changed(
                    build_node_topic(node, "moving"),
                    "true",
                )

                if not CFG.get("verbose", False):
                    logging.info(
                        "%s moving: True (requested target=0)",
                        node_label,
                    )

            submit_coro_from_thread(
                node.open(wait_for_completion=False),
                description=f"open:{st.get('topic_id') or getattr(node, 'name', '')}",
            )

        elif value_u in ("DOWN", "CLOSE"):
            st["command_ts"] = time.time()
            st["pending_target"] = 100
            st["stop_in_progress"] = False

            old_task = st.get("stop_finalize_task")
            if old_task:
                try:
                    old_task.cancel()
                except Exception:
                    pass
            st["stop_finalize_task"] = None
            st["stop_request_pos"] = None
            st["stop_position_changed"] = False

            if not st.get("moving", False):
                st["moving"] = True
                mqtt_publish_if_changed(
                    build_node_topic(node, "moving"),
                    "true",
                )

                if not CFG.get("verbose", False):
                    logging.info(
                        "%s moving: True (requested target=100)",
                        node_label,
                    )

            submit_coro_from_thread(
                node.close(wait_for_completion=False),
                description=f"close:{st.get('topic_id') or getattr(node, 'name', '')}",
            )

        elif value_u == "STOP":
            st["command_ts"] = time.time()
            st["stop_in_progress"] = True
            st["pending_target"] = None
            st["stop_request_pos"] = st.get("last_pos")
            st["stop_position_changed"] = False

            # Cancel any previous STOP finalizer
            old_task = st.get("stop_finalize_task")
            if old_task:
                try:
                    old_task.cancel()
                except Exception:
                    pass

            if not st.get("moving", False):
                st["moving"] = True
                mqtt_publish_if_changed(
                    build_node_topic(node, "moving"),
                    "true",
                )

            submit_coro_from_thread(
                node.stop(),
                description=f"stop:{st.get('topic_id') or getattr(node, 'name', '')}",
            )

            # Robust STOP finalizer
            st["stop_finalize_task"] = submit_coro_from_thread(
                finalize_stop_after_delay(node, stkey),
                description=f"finalize_stop:{st.get('topic_id') or getattr(node, 'name', '')}",
            )

        else:
            try:
                _pos_f = float(payload)
            except Exception:
                logging.warning(
                    "Unsupported command payload '%s' for topic %s",
                    _one_line(payload),
                    _one_line(topic),
                )
                return

            # Validate BEFORE any optimistic state change: only integers 0..100.
            if not math.isfinite(_pos_f) or abs(_pos_f - round(_pos_f)) > 1e-9 or _pos_f < 0 or _pos_f > 100:
                logging.warning(
                    "Invalid numeric command '%s' for topic %s (expected integer 0..100) - ignored",
                    _one_line(payload),
                    _one_line(topic),
                )
                return
            pos = int(round(_pos_f))

            st["command_ts"] = time.time()
            st["pending_target"] = pos
            st["stop_in_progress"] = False

            if not st.get("moving", False):
                st["moving"] = True
                mqtt_publish_if_changed(
                    build_node_topic(node, "moving"),
                    "true",
                )

                if not CFG.get("verbose", False):
                    logging.info(
                        "%s moving: True (requested target=%s)",
                        node_label,
                        pos,
                    )

            submit_coro_from_thread(
                safe_set_position(
                    node,
                    pos,
                    st.get("topic_id") or getattr(node, "name", ""),
                    st,
                ),
                description=f"set_position:{st.get('topic_id') or getattr(node, 'name', '')}:{pos}",
            )

    except Exception:
        logging.exception("mqtt_on_message failed for topic=%s payload=%s", _one_line(topic), _one_line(payload))


def mqtt_on_publish(client, userdata, mid, *args, **kwargs):
    # v2 calls with (client, userdata, mid, reason_code, properties) - the
    # *args are essential: with only (client, userdata, mid) paho raises
    # TypeError in this callback and its loop thread dies on the first
    # PUBACK, after which no publish reaches the broker anymore.
    if CFG.get("verbose", False):
        logging.debug("mqtt_on_publish mid=%s", mid)


mqttc.on_connect = mqtt_on_connect
mqttc.on_message = mqtt_on_message
mqttc.on_publish = mqtt_on_publish
mqttc.on_disconnect = mqtt_on_disconnect

# ============================================================
# KLF / pyvlx cleanup helpers
# ============================================================


async def cleanup_pyvlx_instance(instance, reason=""):
    if instance is not None:
        await instance.aclose(clean=reason in ("shutdown", "session end"))


# ============================================================
# KLF / pyvlx
# ============================================================

def _create_pyvlx_client(stop_event):
    """Share recovery ownership across supervisor-created gateway sessions."""
    return ManagedPyVLX(
        host=CFG["klf_host"], password=CFG["klf_pw"],
        heartbeat_load_all_states=False,
        api_powercycle_enabled=CFG["api_powercycle_enabled"],
        recovery_state=KLF_RECOVERY,
        on_recovery=on_api_powercycle_state,
        on_connection=on_klf_connection_state,
        recovery_allowed=lambda: not RECOVERY_REQUESTED,
        connection_allowed=lambda: not external_recovery_grace_active(),
        stop_event=stop_event, setup_timeout=CFG["connect_timeout"],
    )


async def connect_pyvlx(stop_event: asyncio.Event):
    global pyvlx
    global LAST_KLF_ERROR, LAST_KLF_OK_TS, KLF_RECONNECT_IN, KLF_STATE
    global SERVICE_STATE, SERVICE_DETAIL
    global KLF_REFUSED_COUNT, LAST_EXTERNAL_RECOVERY_TS, WAIT_UNTIL_AFTER_RECOVERY

    backoff = 1.0
    attempt = 0

    while True:
        if WAIT_UNTIL_AFTER_RECOVERY is not None:
            remaining = WAIT_UNTIL_AFTER_RECOVERY - time.time()
            if remaining > 0:
                SERVICE_STATE = "running"
                SERVICE_DETAIL = f"waiting after external recovery ({remaining:.0f}s)"
                publish_service_status()
                publish_bridge_status()
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=min(remaining, 5.0))
                    logging.info("connect_pyvlx aborted during recovery wait")
                    return False
                except asyncio.TimeoutError:
                    pass
                continue
            else:
                WAIT_UNTIL_AFTER_RECOVERY = None

        if stop_event.is_set():
            logging.info("connect_pyvlx aborted by stop request")
            return False

        attempt += 1

        SERVICE_STATE = "running"
        SERVICE_DETAIL = "waiting for KLF"

        KLF_STATE = "klf_connecting"
        KLF_RECONNECT_IN = None
        publish_service_status()
        publish_bridge_status()

        try:
            logging.info("pyvlx connect attempt %d", attempt)
            pyvlx = _create_pyvlx_client(stop_event)
            # Authentication, optional reboot, boot wait and post-boot login have
            # separate bounds in ManagedPyVLX. Do not cancel a valid reboot at
            # the ordinary initial-connect deadline.
            timeout = float(CFG["connect_timeout"])
            if KLF_RECOVERY.ever_connected and CFG["api_powercycle_enabled"]:
                timeout = 3 * timeout + 45.0
            await asyncio.wait_for(pyvlx.load_nodes(), timeout=timeout)

            LAST_KLF_ERROR = None
            LAST_KLF_OK_TS = datetime.now(timezone.utc).isoformat()
            KLF_RECONNECT_IN = None
            KLF_STATE = "klf_connected"

            SERVICE_STATE = "running"
            SERVICE_DETAIL = None

            logging.ok("pyvlx: nodes loaded %d", len(pyvlx.nodes))
            publish_service_status()
            publish_bridge_status()
            KLF_REFUSED_COUNT = 0
            clear_external_recovery()
            return True

        except Exception as e:
            failed_pyvlx = pyvlx
            pyvlx = None
            await cleanup_pyvlx_instance(failed_pyvlx, "connect failed")

            klf_state, err_text = classify_klf_error(e)
            KLF_STATE = klf_state
            LAST_KLF_ERROR = err_text

            if klf_state in KLF_RECOVERY_TRIGGER_STATES:
                KLF_REFUSED_COUNT += 1
            else:
                KLF_REFUSED_COUNT = 0

            publish_recovery_status()

            recovery_enabled = _cfg_bool(CFG.get("external_recovery_enabled", False), False)
            recovery_threshold = int(CFG["external_recovery_threshold"])

            if klf_state in KLF_RECOVERY_TRIGGER_STATES and KLF_REFUSED_COUNT >= recovery_threshold:
                cooldown_ok = (
                    LAST_EXTERNAL_RECOVERY_TS is None
                    or (time.time() - LAST_EXTERNAL_RECOVERY_TS) >= float(CFG["external_recovery_cooldown"])
                )
                if not recovery_enabled:
                    if KLF_REFUSED_COUNT == recovery_threshold:
                        logging.warning(
                            "Recovery threshold reached but external recovery is disabled: count=%d threshold=%d last=%s topic=%s",
                            KLF_REFUSED_COUNT,
                            recovery_threshold,
                            klf_state,
                            CFG["external_recovery_topic"],
                        )
                elif not cooldown_ok:
                    if CFG.get("verbose", False):
                        logging.debug(
                            "External recovery threshold reached but cooldown is active: count=%d threshold=%d last=%s cooldown=%.0fs",
                            KLF_REFUSED_COUNT,
                            recovery_threshold,
                            klf_state,
                            float(CFG["external_recovery_cooldown"]),
                        )
                elif RECOVERY_REQUESTED:
                    if CFG.get("verbose", False):
                        logging.debug(
                            "External recovery already requested: count=%d threshold=%d last=%s reason=%s",
                            KLF_REFUSED_COUNT,
                            recovery_threshold,
                            klf_state,
                            RECOVERY_REASON,
                        )
                else:
                    logging.warning(
                        "Requesting external recovery after %d KLF connection failures (last=%s)",
                        KLF_REFUSED_COUNT,
                        klf_state,
                    )
                    request_external_recovery(klf_state)

            wait_s = min(backoff, CFG["backoff_max"])
            KLF_RECONNECT_IN = wait_s

            SERVICE_STATE = "running"
            if not RECOVERY_REQUESTED:
                SERVICE_DETAIL = f"KLF retry in {wait_s:.1f}s"

            logging.warning("pyvlx connect failed: %r", e)
            RECOVERY_NOTICES.begin()
            record_recovery_failure()
            logging.debug("pyvlx connect error text: %s", err_text)
            logging.debug("classified KLF error as: %s", klf_state)
            logging.debug("reconnect in %.1fs", wait_s)

            publish_service_status()
            publish_bridge_status()

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
                logging.info("connect_pyvlx interrupted during backoff")
                return False
            except asyncio.TimeoutError:
                pass

            backoff = min(backoff * 2, CFG["backoff_max"])


async def poll_rain_sensors_once():
    """Poll rain status once."""
    logging.debug("poll_rain_sensors_once: start")

    recovery_state = recovery_activity_state()
    if should_skip_rain_poll_for_recovery():
        logging.info("rain poll skipped: external recovery %s", recovery_state)
        return

    now = time.time()

    for node in getattr(pyvlx, "nodes", []):
        if not isinstance(node, OpeningDevice):
            continue

        node_name = getattr(node, "name", "")
        node_id = getattr(node, "node_id", None)
        stkey = get_node_state_key(node)
        st = NODE_STATE.setdefault(stkey, {})
        st["node_name"] = node_name
        st["node_id"] = node_id
        st["topic_id"] = get_node_topic_id(node)

        if not node_may_support_rain(node):
            logging.debug(
                "poll_rain_sensors_once: skip rain poll for %s node_id=%s class=%s node_type=%s (rain not supported)",
                node_name,
                node_id,
                type(node).__name__,
                node_type_name_for_log(node),
            )
            clear_retained_rain_topics_for_unsupported_node(node, st)
            continue

        # Only poll nodes that can actually provide limitation/rain info
        if not (hasattr(node, "get_limitation_min") or hasattr(node, "get_limitation")):
            logging.debug(
                "poll_rain_sensors_once: skip rain poll for %s node_id=%s class=%s (no limitation method)",
                node_name,
                node_id,
                type(node).__name__,
            )
            continue

        # Option 2: do not poll rain while the node is moving or very shortly after a command.
        if st.get("moving", False):
            logging.debug(
                "poll_rain_sensors_once: skip rain poll for %s (moving=true)",
                node_name,
            )
            continue

        cmd_ts = st.get("command_ts")
        if cmd_ts and (now - cmd_ts) < 30.0:
            logging.debug(
                "poll_rain_sensors_once: skip rain poll for %s (recent command %.1fs ago)",
                node_name,
                now - cmd_ts,
            )
            continue

        logging.debug(
            "poll_rain_sensors_once: reading rain state for name=%s node_id=%s",
            node_name,
            node_id,
        )

        rain, raw_limit = await read_rain_state(node)

        logging.debug(
            "poll_rain_sensors_once: result name=%s node_id=%s rain=%s raw_limit=%s",
            node_name,
            node_id,
            rain,
            raw_limit,
        )

        if rain is None:
            continue

        topic_id = st.get("topic_id") or node_name or stkey
        prev_rain = st.get("last_published_rain")
        prev_raw = st.get("last_published_rain_raw_limit")
        changed = (prev_rain != rain) or (raw_limit is not None and prev_raw != raw_limit)

        mqtt_publish_if_changed(
            build_node_topic(node, "rain"),
            "true" if rain else "false",
            qos=1,
            retain=True,
        )
        mqtt_publish_if_changed(
            build_node_topic(node, "rain_code"),
            1 if rain else 0,
            qos=1,
            retain=True,
        )
        st["last_published_rain"] = rain

        if _cfg_bool(CFG.get("publish_rain_raw_limit", False), False) and raw_limit is not None:
            mqtt_publish_if_changed(
                build_node_topic(node, "rain_raw_limit"),
                raw_limit,
                qos=1,
                retain=True,
            )
        if raw_limit is not None:
            st["last_published_rain_raw_limit"] = raw_limit

        if changed and not CFG.get("verbose", False):
            if raw_limit is None:
                logging.info("%s rain: %s", topic_id, "true" if rain else "false")
            else:
                logging.info(
                    "%s rain: %s (raw_limit=%s)",
                    topic_id,
                    "true" if rain else "false",
                    raw_limit,
                )

def _node_is_moving_for_refresh(node, st: dict) -> bool:
    """Skip status refresh while a node is moving: a StatusRequest issued
    mid-travel can make the KLF emit spurious completion/overruled
    notifications (same rationale as pyvlx's own heartbeat)."""
    if st.get("moving") or st.get("stop_in_progress"):
        return True
    return bool(getattr(node, "is_opening", False) or getattr(node, "is_closing", False))


async def _refresh_node_status(node) -> bool:
    """Request the current status of one node. Returns True only if the
    KLF actually answered.

    Uses pyvlx's StatusRequest API directly (present in all released
    pyvlx versions; their heartbeat uses it the same way). Falls back to
    node.update_status() where that helper exists (newer/unreleased
    pyvlx) if the StatusRequest class cannot be imported.
    """
    if pyvlx is None:
        return False
    StatusRequest = None
    try:
        from pyvlx.api.status_request import StatusRequest as _SR
        StatusRequest = _SR
    except Exception:
        StatusRequest = None

    if StatusRequest is not None:
        req = StatusRequest(pyvlx, node.node_id)
        await req.do_api_call()
        return bool(getattr(req, "success", False))

    if hasattr(node, "update_status"):
        # Fallback only (StatusRequest unavailable): success cannot be
        # verified on this path, so a completed call counts as answered.
        await node.update_status()
        return True
    return False


async def status_refresh_task():
    """Gently re-read each node's status at a long interval.

    The KLF200 house status monitor pushes changes, but on some setups
    (old pyvlx heartbeat behavior, missed frames) idle nodes would
    otherwise look stale forever and trigger the stale-session reconnect.
    This refresh uses _refresh_node_status() (pyvlx StatusRequest API), updates the
    last-update timestamp on every successful response, and runs the full
    node-update handling when the position actually changed without a
    callback. Moving nodes are skipped (see _node_is_moving_for_refresh).
    """
    try:
        interval = int(float(CFG.get("status_refresh_interval", 300) or 0))
    except Exception:
        interval = 300
    if interval <= 0:
        logging.debug("status refresh disabled (status_refresh_interval=0)")
        return

    while True:
        await asyncio.sleep(interval)
        try:
            if KLF_STATE != "klf_connected" or pyvlx is None:
                continue

            for node in list(getattr(pyvlx, "nodes", []) or []):
                if not isinstance(node, OpeningDevice):
                    continue
                stkey = get_node_state_key(node)
                with STATE_LOCK:
                    st = NODE_STATE.get(stkey)
                if st is None or _node_is_moving_for_refresh(node, st):
                    continue

                old_pos = parse_position(node)
                try:
                    connection_token = capture_klf_connection()
                    _refresh_ok = await asyncio.wait_for(
                        _refresh_node_status(node),
                        timeout=max(5.0, float(CFG.get("rain_read_timeout", 15.0) or 15.0)),
                    )
                except Exception as exc:
                    logging.warning(
                        "status refresh failed for %s: %s",
                        st.get("topic_id") or stkey,
                        _compact_exception_text(exc),
                    )
                    continue
                if not klf_connection_is_current(connection_token):
                    continue
                if not _refresh_ok:
                    # pyvlx swallows its internal timeout - without an actual
                    # response we must not fake freshness.
                    logging.warning(
                        "status refresh failed for %s: no response from KLF",
                        st.get("topic_id") or stkey,
                    )
                    continue

                note_klf_runtime_success("status_refresh", connection_token)
                # Successful KLF response = alive + fresh state, even if the
                # response frame was consumed without a device callback.
                with STATE_LOCK:
                    st["last_update_ts"] = time.time()
                new_pos = parse_position(node)
                if new_pos is not None and new_pos != old_pos and new_pos != st.get("last_published_pos"):
                    await on_node_update(node)
                await asyncio.sleep(0.5)

        except asyncio.CancelledError:
            return
        except Exception:
            logging.exception("status_refresh_task error")
            await asyncio.sleep(5)


async def poll_rain_sensors():
    """
    Poll indirect rain status only for window nodes with a rain sensor.
    """
    interval = max(60, int(float(CFG.get("rain_poll_interval", 300))))

    while True:
        try:
            await poll_rain_sensors_once()
        except Exception:
            logging.exception("poll_rain_sensors failed")

        await asyncio.sleep(interval)


# ============================================================
# Background tasks
# ============================================================

async def publish_initial_snapshot():
    await asyncio.sleep(CFG["initial_delay"])

    for node in getattr(pyvlx, "nodes", []):
        if not isinstance(node, OpeningDevice):
            continue

        try:
            stkey = get_node_state_key(node)
            st = NODE_STATE.setdefault(stkey, {})
            st["node_name"] = getattr(node, "name", "")
            st["node_id"] = getattr(node, "node_id", None)
            st["topic_id"] = get_node_topic_id(node)

            pos = parse_position(node)
            if pos is not None and _is_initial_unknown_position(node, st):
                pos = None
            elif pos is not None:
                st["ever_position_seen"] = True
                st["session_position_seen"] = True
            if pos is not None:
                st["last_published_pos"] = pos
                st["last_pos"] = pos
                mqtt_publish_if_changed(
                    build_node_topic(node, "position"),
                    pos,
                )

            mqtt_publish_if_changed(
                build_node_topic(node, "moving"),
                "true" if st.get("moving") else "false",
            )

            if not CFG.get("verbose", False):
                topic_id = st.get("topic_id") or getattr(node, "name", "") or stkey
                if pos is not None:
                    logging.info("startup %s position: %s", topic_id, pos)
                    st["last_logged_pos"] = pos
                    st["last_pos_log_ts"] = time.time()
                logging.info(
                    "startup %s moving: %s",
                    topic_id,
                    "true" if st.get("moving") else "false",
                )

        except Exception:
            logging.exception(
                "publish_initial_snapshot failed for %s",
                getattr(node, "name", ""),
            )


async def publish_health_task():
    await asyncio.sleep(60)

    while True:
        try:
            if not os.path.exists(LOGFILE):
                # External deletion while idle: this very log call triggers
                # the handler's rescue of the previous file content (.1).
                logging.warning("Log file disappeared (external deletion?) - previous content is rescued as backup by the log handler")
            # Full republication once a minute: clearing the dedup memory
            # makes publish_bridge_status resend every status/code/health
            # topic, so no retained status can stay stale for long.
            with MQTT_LOCK:
                LAST_PUBLISHED.clear()
            publish_bridge_status()
            # Self-healing retained status: forcibly republish the two topics
            # the UI/Loxone rely on, so a single lost publish cannot leave a
            # stale retained status (e.g. klf_connecting) behind forever.
            _root = CFG['root_topic']
            mqtt_publish(f"{_root}/status_live", KLF_STATE, qos=1, retain=True)
            with MQTT_LOCK:
                LAST_PUBLISHED[f"{_root}/status_live"] = str(KLF_STATE)
            mqtt_publish(f"{_root}/service_status", SERVICE_STATE, qos=1, retain=True)
            with MQTT_LOCK:
                LAST_PUBLISHED[f"{_root}/service_status"] = str(SERVICE_STATE)
            # Numeric twins for Loxone consumers (same-value forced republish).
            _live_code = state_code(KLF_STATE, KLF_STATUS_CODE_MAP, 99)
            mqtt_publish(f"{_root}/status_live_code", _live_code, qos=1, retain=True)
            with MQTT_LOCK:
                LAST_PUBLISHED[f"{_root}/status_live_code"] = str(_live_code)
            _svc_code = state_code(SERVICE_STATE, SERVICE_STATUS_CODE_MAP, 99)
            mqtt_publish(f"{_root}/service_status_code", _svc_code, qos=1, retain=True)
            with MQTT_LOCK:
                LAST_PUBLISHED[f"{_root}/service_status_code"] = str(_svc_code)
            _overall_code = state_code(compute_overall_status(), STATUS_CODE_MAP, 0)
            mqtt_publish(f"{_root}/status_code", _overall_code, qos=1, retain=True)
            with MQTT_LOCK:
                LAST_PUBLISHED[f"{_root}/status_code"] = str(_overall_code)
        except Exception:
            logging.exception("publish_health_task error")
        await asyncio.sleep(60)


async def moving_watchdog():
    while True:
        try:
            now = time.time()

            for stkey, st in list(NODE_STATE.items()):
                if not st.get("moving"):
                    continue

                # Also clear nodes moved without a bridge command (manual/external):
                # fall back to last update / first-seen-moving timestamps.
                ref_ts = st.get("command_ts") or st.get("last_update_ts") or st.get("moving_since")
                if not ref_ts:
                    st["moving_since"] = now
                    continue

                if now - ref_ts > CFG["moving_timeout"]:
                    st["moving"] = False
                    st["pending_target"] = None
                    st["stop_in_progress"] = False
                    st["stop_request_pos"] = None
                    st["stop_position_changed"] = False
                    st["command_ts"] = None
                    st["moving_since"] = None

                    node_label = st.get("topic_id") or st.get("node_name") or stkey

                    mqtt_publish_if_changed(
                        f"{CFG['root_topic']}/{node_label}/moving",
                        "false",
                    )

                    logging.warning(
                        "watchdog: %s forced to moving=false after timeout",
                        node_label,
                    )

        except Exception:
            logging.exception("moving_watchdog error")

        await asyncio.sleep(1.0)


async def finalize_stop_after_delay(node, stkey: str, delay: float = 1.5, confirm_gap: float = 0.5):
    """
    Robust STOP Finalizer
    """
    try:
        await asyncio.sleep(delay)

        st = NODE_STATE.setdefault(stkey, {})
        if not st.get("stop_in_progress", False):
            return

        pos1 = parse_position(node)

        await asyncio.sleep(confirm_gap)

        st = NODE_STATE.setdefault(stkey, {})
        if not st.get("stop_in_progress", False):
            return

        pos2 = parse_position(node)

        final_pos = pos2 if pos2 is not None else pos1
        stop_request_pos = st.get("stop_request_pos")

        stable = (pos1 is not None and pos2 is not None and pos1 == pos2)
        changed_since_stop = (
            stop_request_pos is not None
            and final_pos is not None
            and final_pos != stop_request_pos
        )

        if stable or changed_since_stop:
            prev_moving = bool(st.get("moving", False))

            if final_pos is not None:
                last_pub = st.get("last_published_pos")
                if final_pos != last_pub:
                    st["last_published_pos"] = final_pos
                    st["last_pos"] = final_pos
                    st["last_target"] = final_pos
                    mqtt_publish_if_changed(
                        build_node_topic(node, "position"),
                        final_pos,
                    )

            st["moving"] = False
            st["stop_in_progress"] = False
            st["pending_target"] = None
            st["stop_request_pos"] = None
            st["stop_position_changed"] = False

            if prev_moving:
                mqtt_publish_if_changed(
                    build_node_topic(node, "moving"),
                    "false",
                )
                logging.info(
                    "%s moving: False (STOP finalizer pos=%s stable=%s changed_since_stop=%s)",
                    st.get("topic_id") or st.get("node_name") or stkey,
                    final_pos,
                    stable,
                    changed_since_stop,
                )

    except asyncio.CancelledError:
        return
    except Exception:
        logging.exception("finalize_stop_after_delay failed")


# ============================================================
# Node-Update-Handler
# ============================================================
def _should_log_position_change(st: dict, pos: Optional[int], is_terminal: bool) -> bool:
    """Throttle intermediate position logs: terminal positions always,
    otherwise at most every 5% travelled or every 30 seconds per node."""
    if pos is None:
        return False
    if is_terminal:
        return True
    last_logged = st.get("last_logged_pos")
    if last_logged is None:
        return True
    if abs(pos - last_logged) >= 5:
        return True
    last_ts = st.get("last_pos_log_ts") or 0.0
    return (time.time() - last_ts) >= 30.0


async def on_node_update(node):
    # Serialize shared NODE_STATE against the MQTT thread. The handler body
    # contains no awaits, so holding the lock here never blocks the loop.
    with STATE_LOCK:
        await _on_node_update_locked(node)


async def _on_node_update_locked(node):
    try:
        stkey = get_node_state_key(node)
        st = NODE_STATE.setdefault(stkey, {})
        st["node_name"] = getattr(node, "name", "")
        st["node_id"] = getattr(node, "node_id", None)
        st["topic_id"] = get_node_topic_id(node)
        st["last_update_ts"] = time.time()

        pos = parse_position(node)
        target = parse_target(node, st)
        _unknown_pos = _is_initial_unknown_position(node, st)
        _unknown_tgt = _is_initial_unknown_target(node, st)
        if pos is not None and _unknown_pos:
            pos = None
        elif pos is not None:
            st["ever_position_seen"] = True
            st["session_position_seen"] = True
        if target is not None and _unknown_tgt:
            target = None
        run_status = get_run_status(node)
        state_str = get_state(node)
        remaining_time = parse_remaining_time(node)

        node_label = st.get("topic_id") or st.get("node_name") or stkey

        # Publish position only on change
        position_changed = False

        if pos is not None:
            last_pub = st.get("last_published_pos")
            if pos != last_pub:
                position_changed = True
                st["last_published_pos"] = pos
                st["last_pos"] = pos
                mqtt_publish_if_changed(
                    build_node_topic(node, "position"),
                    pos,
                )

        if target is not None:
            st["last_target"] = target

        if run_status:
            st["last_run_status"] = run_status

        # Check StatusReply (e.g., STOP / OVERRULED)
        is_overruled = False
        last_reply_str = ""

        try:
            last_reply = getattr(node, "last_frame_status_reply", None)
            last_reply_str = str(last_reply).upper() if last_reply is not None else ""
            is_overruled = "OVERRULED" in last_reply_str
        except Exception:
            last_reply_str = ""
            is_overruled = False

        prev_moving = bool(st.get("moving", False))

        if not st.get("stop_in_progress", False):
            old_task = st.get("stop_finalize_task")
            if old_task:
                try:
                    old_task.cancel()
                except Exception:
                    pass
                st["stop_finalize_task"] = None

        # Base decision
        if st.get("stop_in_progress", False) and is_overruled:
            moving = True
        else:
            moving = should_be_moving(
                st,
                pos,
                target,
                run_status,
                state_str,
            )

        rs_upper = str(run_status or "").upper()
        state_u = str(state_str or "").upper().strip()

        reached_target = (
            pos is not None and target is not None and abs(pos - target) <= 1
        )

        explicit_done = (
            state_u == "5"
            or "DONE" in state_u
            or "COMPLETED" in rs_upper
            or "COMMAND_COMPLETED_OK" in rs_upper
        )

        cmd_ts = st.get("command_ts")
        recent_cmd = False
        if cmd_ts:
            recent_cmd = (time.time() - cmd_ts) < 20.0

        no_active_run = "INACTIVE" in rs_upper or not any(k in rs_upper for k in (
            "EXECUTION_ACTIVE",
            "EXECUTING",
            "RUNNING",
            "IN_PROGRESS",
            "ACTIVE",
        ))

        stable_or_idle = (
            remaining_time in (None, 0)
            or str(remaining_time).strip() in ("", "0")
        )

        stale_target = (
            pos is not None
            and target is not None
            and abs(pos - target) > 1
        )

        # External / manual position adjustment
        external_manual_final = (
            stale_target
            and not recent_cmd
            and no_active_run
            and stable_or_idle
            and (
                position_changed
                or explicit_done
                or state_u == "5"
            )
        )

        stop_request_pos = st.get("stop_request_pos")

        # A changed stable position after STOP means STOP completed
        if (
            st.get("stop_in_progress", False)
            and stop_request_pos is not None
            and pos is not None
            and pos != stop_request_pos
        ):
            st["stop_position_changed"] = True

        stop_finished = (
            st.get("stop_in_progress", False)
            and (
                reached_target
                or explicit_done
                or st.get("stop_position_changed", False)
            )
        )

        if stop_finished:
            st["moving"] = False
            st["stop_in_progress"] = False
            st["pending_target"] = None
            st["stop_request_pos"] = None
            st["stop_position_changed"] = False
            if pos is not None:
                st["last_target"] = pos
            moving = False

        elif external_manual_final:
            st["moving"] = False
            st["pending_target"] = None
            st["stop_in_progress"] = False
            st["stop_request_pos"] = None
            st["stop_position_changed"] = False
            st["command_ts"] = None

            if pos is not None:
                st["last_target"] = pos

            moving = False

            if (
                not CFG.get("verbose", False)
                and pos is not None
                and target is not None
                and abs(pos - target) > 1
            ):
                logging.info(
                    "%s manual position adopted: pos=%s old_target=%s",
                    node_label,
                    pos,
                    target,
                )


        elif reached_target or explicit_done:
            st["moving"] = False
            st["pending_target"] = None
            st["stop_in_progress"] = False
            st["stop_request_pos"] = None
            st["stop_position_changed"] = False
            if pos is not None:
                st["last_target"] = pos
            moving = False

        else:
            st["moving"] = moving
            if moving and not prev_moving:
                st["moving_since"] = time.time()
            elif not moving:
                st["moving_since"] = None

# Publish moving only on change
        if prev_moving != st["moving"]:
            mqtt_publish_if_changed(
                build_node_topic(node, "moving"),
                "true" if st["moving"] else "false",
            )
            if CFG.get("verbose", False):
                logging.info(
                    "%s moving: %s (state=%s run_status=%s target=%s pos=%s pending_target=%s stop_in_progress=%s stop_request_pos=%s stop_position_changed=%s)",
                    node_label,
                    st["moving"],
                    state_str,
                    run_status,
                    target,
                    pos,
                    st.get("pending_target"),
                    st.get("stop_in_progress"),
                    st.get("stop_request_pos"),
                    st.get("stop_position_changed"),
                )
            else:
                if target is not None:
                    logging.info(
                        "%s moving: %s (pos=%s target=%s)",
                        node_label,
                        st["moving"],
                        pos,
                        target,
                    )
                else:
                    logging.info(
                        "%s moving: %s (pos=%s)",
                        node_label,
                        st["moving"],
                        pos,
                    )

        if position_changed and pos is not None:
            _is_terminal_pos = bool(
                stop_finished or reached_target or explicit_done or not st["moving"]
            )
            if not CFG.get("verbose", False):
                # Log every terminal position, intermediate positions throttled
                # (>=5% travelled or >=30s since last log) so travels remain
                # traceable without flooding the log / SD card.
                if _should_log_position_change(st, pos, _is_terminal_pos):
                    logging.info(
                        "%s position: %s (target=%s moving=%s)",
                        node_label, pos, target, st["moving"],
                    )
                    st["last_logged_pos"] = pos
                    st["last_pos_log_ts"] = time.time()
            else:
                logging.debug(
                    "%s position: %s (target=%s moving=%s)",
                    node_label, pos, target, st["moving"],
                )

    except Exception:
        logging.exception("on_node_update")


# ============================================================
# Commands
# ============================================================
async def safe_set_position(device, value: int, name: str, st: dict):
    node_label = st.get("topic_id") or name
    v = scale_to_device(value)
    if v is None:
        logging.warning("safe_set_position: invalid value for %s: %s", node_label, value)
        mqtt_publish(f"{CFG['root_topic']}/{name}/set/ack", f"ERROR:INVALID:{value}", qos=1, retain=False)
        return False

    last_exc: Optional[Exception] = None
    try:
        connection_token = capture_klf_connection()
        await device.set_position(v, wait_for_completion=False)
        note_klf_runtime_success(f"command:{node_label}:set_position", connection_token)
        if CFG.get("verbose", False):
            logging.debug("safe_set_position ok for %s: requested=%s device=%s", node_label, value, v)
        else:
            logging.info("%s command ok: set_position %s", node_label, value)
        return True
    except Exception as exc:
        last_exc = exc
        if CFG.get("verbose", False):
            logging.exception("safe_set_position failed for %s", node_label)
        else:
            logging.error("%s command failed: set_position %s", node_label, value)

    # A timeout or connection failure can leave the original operation uncertain.
    # Do not turn it into an automatic OPEN/CLOSE retry, including during recovery.
    if isinstance(last_exc, (PyVLXException, OSError, asyncio.TimeoutError)):
        note_klf_runtime_failure(last_exc, f"command:{node_label}:set_position:{value}")
        mqtt_publish(f"{CFG['root_topic']}/{name}/set/ack", f"ERROR:{value}", qos=1, retain=False)
        return False

    try:
        if value == 0:
            connection_token = capture_klf_connection()
            await device.open(wait_for_completion=False)
            note_klf_runtime_success(f"command:{node_label}:OPEN", connection_token)
            if not CFG.get("verbose", False):
                logging.info("%s command ok: OPEN", node_label)
            return True
        if value == 100:
            connection_token = capture_klf_connection()
            await device.close(wait_for_completion=False)
            note_klf_runtime_success(f"command:{node_label}:CLOSE", connection_token)
            if not CFG.get("verbose", False):
                logging.info("%s command ok: CLOSE", node_label)
            return True
    except Exception as exc:
        last_exc = exc
        if CFG.get("verbose", False):
            logging.exception("safe_set_position fallback failed for %s", node_label)
        else:
            if value == 0:
                logging.error("%s command failed: OPEN", node_label)
            elif value == 100:
                logging.error("%s command failed: CLOSE", node_label)
            else:
                logging.error("%s command failed: fallback for %s", node_label, value)

    if last_exc is not None:
        note_klf_runtime_failure(last_exc, f"command:{node_label}:set_position:{value}")
    mqtt_publish(f"{CFG['root_topic']}/{name}/set/ack", f"ERROR:{value}", qos=1, retain=False)
    return False


def _latest_node_update_age() -> Optional[float]:
    """
    Age in seconds of the newest node update we have seen from the KLF.
    Returns None if no node update has been observed yet.
    """
    latest = None
    now = time.time()

    for st in list(NODE_STATE.values()):
        ts = st.get("last_update_ts")
        if not ts:
            continue
        latest = ts if latest is None else max(latest, ts)

    if latest is None:
        return None
    return max(0.0, now - latest)


async def event_stale_monitor_task():
    """
    Diagnostic-only monitor for the event-driven KLF update path.

    This does NOT poll node positions. It only warns if we have not received any
    node update event for a long time while the bridge is otherwise connected.
    Useful to detect a KLF that is connected but stopped delivering updates.
    """
    interval = max(30, int(float(CFG.get("event_monitor_interval", 60))))
    threshold = max(interval * 2, int(float(CFG.get("event_stale_warn_seconds", 900))))
    warned = False

    while True:
        try:
            await asyncio.sleep(interval)

            if KLF_STATE != "klf_connected":
                warned = False
                continue

            if any_node_moving():
                warned = False
                continue

            age = _latest_node_update_age()
            if age is None:
                continue

            if age >= threshold:
                if not warned:
                    logging.warning(
                        "event monitor: no node update received from KLF for %.0fs (threshold=%ss); positions may be stale",
                        age,
                        threshold,
                    )
                    warned = True

            reconnect_stale = float(CFG.get("klf_reconnect_stale_seconds", 3600) or 0)
            if reconnect_stale > 0 and age >= max(threshold, reconnect_stale):
                # Connected but silent for very long: rebuild the session
                # instead of publishing stale state forever.
                request_klf_reconnect(f"no KLF node update for {age:.0f}s")
                warned = True
            elif age < threshold:
                warned = False

        except asyncio.CancelledError:
            return
        except Exception:
            logging.exception("event_stale_monitor_task failed")


async def recovery_clear_monitor_task():
    """
    Clears a requested external recovery after the configured grace time once the KLF is connected again.

    This also covers preventive recovery requests where the external automation does not actually
    power-cycle the KLF. Without this monitor, retained recovery topics can stay on
    powercycle_required=true although the bridge is healthy again.
    """
    while True:
        try:
            await asyncio.sleep(5)
            if not RECOVERY_REQUESTED:
                continue
            if WAIT_UNTIL_AFTER_RECOVERY is None:
                continue
            if time.time() < WAIT_UNTIL_AFTER_RECOVERY:
                continue

            if SERVICE_STATE == "running":
                # Grace elapsed: after a power-cycle (or preventive cycle) the
                # old KLF connection cannot be trusted - rebuild the session.
                # connect_pyvlx() clears the recovery state on success.
                request_klf_reconnect(f"external recovery grace elapsed (reason={RECOVERY_REASON})")

        except asyncio.CancelledError:
            return
        except Exception:
            logging.exception("recovery_clear_monitor_task failed")


async def recovery_waiting_monitor_task():
    """Triggers external recovery automatically after cooldown expires if the KLF is still not connected."""
    global RECOVERY_WAITING, RECOVERY_WAITING_REASON, RECOVERY_WAITING_UNTIL, SERVICE_DETAIL, KLF_REFUSED_COUNT
    while True:
        try:
            await asyncio.sleep(5)
            if not RECOVERY_WAITING:
                continue
            if api_recovery_has_priority():
                continue

            if KLF_STATE == "klf_connected":
                logging.ok("External recovery waiting cleared: KLF connected before cooldown elapsed")
                RECOVERY_WAITING = False
                RECOVERY_WAITING_REASON = None
                RECOVERY_WAITING_UNTIL = None
                KLF_REFUSED_COUNT = 0
                if SERVICE_DETAIL and str(SERVICE_DETAIL).startswith("external recovery waiting:"):
                    SERVICE_DETAIL = None
                publish_recovery_status()
                publish_service_status()
                publish_bridge_status()
                continue
            if RECOVERY_WAITING_UNTIL is None:
                RECOVERY_WAITING_UNTIL = time.time() + _external_recovery_cooldown_remaining()
                publish_recovery_status()
                continue
            if time.time() < RECOVERY_WAITING_UNTIL:
                continue
            reason = RECOVERY_WAITING_REASON or KLF_STATE or "klf_disconnected"
            logging.warning("External recovery cooldown elapsed; requesting recovery now: waiting_reason=%s current_state=%s", reason, KLF_STATE)
            request_external_recovery(reason)
        except asyncio.CancelledError:
            return
        except Exception:
            logging.exception("recovery_waiting_monitor_task failed")


async def preventive_recovery_task():
    """
    Optional preventive recovery request every X hours.
    Disabled by default (preventive_recovery_hours = 0).
    Only if KLF is connected and nothing is moving.
    """
    hours = float(CFG.get("preventive_recovery_hours", 0.0))
    if hours <= 0:
        return

    interval = hours * 3600.0
    last_request_ts = time.time()

    while True:
        try:
            await asyncio.sleep(60)

            if not CFG.get("external_recovery_enabled", False):
                continue
            if RECOVERY_REQUESTED:
                continue
            if KLF_STATE != "klf_connected":
                continue
            if any_node_moving():
                continue

            if (time.time() - last_request_ts) >= interval:
                logging.warning("Requesting preventive external recovery")
                request_external_recovery("preventive_interval")
                last_request_ts = time.time()

        except asyncio.CancelledError:
            return
        except Exception:
            logging.exception("preventive_recovery_task error")


def _register_node_callbacks():
    """Register update callbacks on the current pyvlx instance."""
    for node in pyvlx.nodes:
        if not isinstance(node, OpeningDevice):
            continue

        stkey = get_node_state_key(node)
        st = NODE_STATE.setdefault(stkey, {
            "node_name": getattr(node, "name", ""),
            "node_id": getattr(node, "node_id", None),
            "topic_id": get_node_topic_id(node),
            "last_pos": None,
            "last_target": None,
            "pending_target": None,
            "moving": False,
            "command_ts": None,
            "last_run_status": None,
            "last_published_pos": None,
            "last_update_ts": 0.0,
            "stop_in_progress": False,
        })

        st["node_name"] = getattr(node, "name", "")
        st["node_id"] = getattr(node, "node_id", None)
        st["topic_id"] = get_node_topic_id(node)
        # New KLF session: the raw-124 initial sentinel must be suppressed
        # again until a real position arrives in this session.
        st["session_position_seen"] = False

        async def _node_cb(_received, _node=node):
            # pyvlx does `await device_updated_cb(node)` - the callback MUST
            # be a coroutine function. Returning None (e.g. from
            # run_coroutine_threadsafe) raises TypeError in pyvlx on every
            # frame and floods the log with task exceptions.
            await on_node_update(_node)

        try:
            node.register_device_updated_cb(_node_cb)
        except Exception:
            logging.exception(
                "register_device_updated_cb failed for %s",
                getattr(node, "name", ""),
            )

        logging.debug(
            "watching node: name=%s node_id=%s topic_id=%s class=%s node_type=%s supports_rain=%s",
            getattr(node, "name", ""),
            getattr(node, "node_id", None),
            get_node_topic_id(node),
            type(node).__name__,
            node_type_name_for_log(node),
            node_may_support_rain(node),
        )


def _prune_removed_nodes():
    """Clear retained topics/state for nodes that no longer exist (reconnect)."""
    try:
        current_keys = {
            get_node_state_key(n)
            for n in getattr(pyvlx, "nodes", [])
            if isinstance(n, OpeningDevice)
        }
    except Exception:
        return

    with STATE_LOCK:
        for stkey in list(NODE_STATE.keys()):
            if stkey in current_keys:
                continue
            st = NODE_STATE.pop(stkey, {})
            topic_id = st.get("topic_id") or (str(st.get("node_id")) if st.get("node_id") is not None else None)
            if topic_id:
                for suffix in ("position", "moving", "rain", "rain_code", "rain_raw_limit"):
                    t = f"{CFG['root_topic']}/{topic_id}/{suffix}"
                    mqtt_publish(t, "", qos=1, retain=True)
                    LAST_PUBLISHED.pop(t, None)
            _nid = st.get("node_id")
            if _nid is not None:
                for _suffix in ("name", "node_id"):
                    t = f"{CFG['root_topic']}/{_nid}/{_suffix}"
                    mqtt_publish(t, "", qos=1, retain=True)
                    LAST_PUBLISHED.pop(t, None)
            _sname = sanitize_topic_part(st.get("node_name", "") or "")
            if _sname:
                t = f"{CFG['root_topic']}/name_map/{_sname}"
                mqtt_publish(t, "", qos=1, retain=True)
                LAST_PUBLISHED.pop(t, None)
            logging.info("pruned state/retained topics for removed node %s", stkey)


def _reset_node_update_timestamps():
    # A fresh load_nodes()/snapshot counts as fresh KLF state, so the stale
    # monitor does not immediately trigger another reconnect.
    now = time.time()
    with STATE_LOCK:
        for st in NODE_STATE.values():
            # Always refresh: load_nodes() just delivered fresh node state.
            st["last_update_ts"] = now


async def _run_klf_session(stop_event: asyncio.Event, reconnect_event: asyncio.Event) -> bool:
    """Connect, register nodes and run until stop or reconnect is requested.

    Returns True when the session ended and the caller should reconnect.
    """
    global pyvlx, KLF_STATE, KLF_SESSION_ACTIVE

    ok = await connect_pyvlx(stop_event)
    if not ok:
        return False

    _prune_removed_nodes()
    _register_node_callbacks()

    try:
        publish_node_metadata()
    except Exception:
        logging.exception("publish_node_metadata failed during startup")

    _reset_node_update_timestamps()

    KLF_SESSION_ACTIVE = True
    tasks = [
        asyncio.create_task(publish_initial_snapshot()),
        asyncio.create_task(publish_health_task()),
        asyncio.create_task(moving_watchdog()),
        asyncio.create_task(poll_rain_sensors()),
        asyncio.create_task(status_refresh_task()),
        asyncio.create_task(preventive_recovery_task()),
        asyncio.create_task(recovery_clear_monitor_task()),
        asyncio.create_task(recovery_waiting_monitor_task()),
        asyncio.create_task(event_stale_monitor_task()),
    ]

    try:
        while not stop_event.is_set() and not reconnect_event.is_set():
            await asyncio.sleep(0.5)
    finally:
        KLF_SESSION_ACTIVE = False
        if stop_event.is_set():
            request_shutdown(stop_event)
        elif pyvlx is not None:
            pyvlx.begin_shutdown()
        await cancel_bridge_commands()
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        except Exception:
            pass

        # Disconnect pyvlx cleanly without rebooting the gateway
        try:
            await cleanup_pyvlx_instance(pyvlx, "shutdown" if stop_event.is_set() else "session end")
            pyvlx = None
        except Exception:
            logging.debug("pyvlx cleanup at session end failed", exc_info=True)

    if not stop_event.is_set():
        KLF_STATE = "klf_disconnected"
        publish_service_status()
        publish_bridge_status()
        return True
    return False


# ============================================================
# Main
# ============================================================
async def main():
    global pyvlx
    global SERVICE_STATE, SERVICE_DETAIL, KLF_STATE
    global MAIN_LOOP, RECONNECT_EVENT, KLF_SESSION_ACTIVE, SHUTDOWN_REQUESTED

    SERVICE_STATE = "starting"
    SERVICE_DETAIL = "initializing"

    stop_event = asyncio.Event()
    reconnect_event = asyncio.Event()
    RECONNECT_EVENT = reconnect_event
    loop = asyncio.get_running_loop()
    MAIN_LOOP = loop
    notification_task = asyncio.create_task(recovery_notification_worker())

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, request_shutdown, stop_event)
        except NotImplementedError:
            pass

    try:
        logging.debug("KLF host: %s", CFG["klf_host"])
        logging.debug("MQTT broker: %s:%s", CFG["mqtt_host"], CFG["mqtt_port"])
        logging.debug("Topic identifier mode: %s", get_topic_identifier_mode())
        logging.debug(
            "Status mode: positions via KLF events, rain via polling every %ss",
            max(60, int(float(CFG.get("rain_poll_interval", 300)))),
        )

        mqttc.loop_start()
        try:
            mqttc.connect_async(CFG["mqtt_host"], CFG["mqtt_port"], 60)
        except Exception:
            logging.exception("mqtt connect_async failed")

        clear_external_recovery()
        publish_service_status()
        publish_bridge_status()

        SERVICE_STATE = "running"
        SERVICE_DETAIL = "connecting to KLF"

        # Session supervisor: (re)connect whenever the KLF session ends
        # (reconnect requested via recovery/stale/failure paths).
        while not stop_event.is_set():
            reconnect_event.clear()
            try:
                should_reconnect = await _run_klf_session(stop_event, reconnect_event)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Contain session failures: log, brief backoff, reconnect
                # instead of exiting the whole daemon (systemd would
                # otherwise restart it after RestartSec anyway).
                KLF_SESSION_ACTIVE = False
                logging.exception("KLF session failed with unexpected error - reconnecting")
                KLF_STATE = "klf_disconnected"
                # The session's own cleanup only covers the post-task segment;
                # disconnect a possibly half-initialized instance here so the
                # next connect attempt cannot leak it.
                try:
                    _failed_pyvlx = pyvlx
                    pyvlx = None
                    await cleanup_pyvlx_instance(_failed_pyvlx, "session exception")
                except Exception:
                    pass
                should_reconnect = True
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass
            if stop_event.is_set() or not should_reconnect:
                break
            logging.warning("KLF session ended - reconnecting")
            SERVICE_STATE = "running"
            SERVICE_DETAIL = "reconnecting to KLF"
            publish_service_status()
            publish_bridge_status()

        logging.info("shutdown requested")

    except asyncio.CancelledError:
        logging.info("main loop cancelled, exiting")
        SERVICE_STATE = "stopping"
        SERVICE_DETAIL = "cancelled"
        publish_service_status()
        publish_bridge_status()
        clear_external_recovery()

    except Exception:
        logging.exception("Unexpected error in main loop")
        SERVICE_STATE = "stopping"
        SERVICE_DETAIL = "unexpected error"
        publish_service_status()
        publish_bridge_status()
        clear_external_recovery()

    finally:
        SHUTDOWN_REQUESTED = True
        await cancel_bridge_commands()
        if pyvlx is not None:
            await cleanup_pyvlx_instance(pyvlx, "shutdown" if stop_event.is_set() else "session exception")
            pyvlx = None
        notification_task.cancel()
        await asyncio.gather(notification_task, return_exceptions=True)
        # Session tasks and the pyvlx instance are cleaned up by
        # _run_klf_session() when the session ends.
        try:
            KLF_STATE = "stopped"
            SERVICE_STATE = "stopped"
            SERVICE_DETAIL = None
            clear_external_recovery()
            publish_service_status()
            publish_bridge_status()
            if LAST_PUBLISH_INFO is not None:
                try:
                    LAST_PUBLISH_INFO.wait_for_publish(timeout=2.0)
                except Exception:
                    pass
            await asyncio.sleep(0.2)
        except Exception:
            pass

        try:
            mqttc.loop_stop()
        except Exception:
            pass


def capture_klf_connection():
    """Identify the socket and setup/recovery generation owning an operation."""
    gateway = pyvlx
    if gateway is None or not gateway.connection.connected:
        return None
    return (gateway, gateway.connection.transport,
            gateway._connection_generation, gateway._recovery_generation)


def klf_connection_is_current(token, allow_recovering=False):
    if token is None:
        return False
    gateway, transport, connection_generation, recovery_generation = token
    return (gateway is pyvlx and gateway.connection.connected
            and gateway.connection.transport is transport
            and gateway._connection_generation == connection_generation
            and gateway._recovery_generation == recovery_generation
            and not gateway._closing
            and (allow_recovering or not gateway._recovering))


def request_shutdown(stop_event):
    global SHUTDOWN_REQUESTED
    SHUTDOWN_REQUESTED = True
    if pyvlx is not None:
        pyvlx.begin_shutdown()
    stop_event.set()


async def cancel_bridge_commands():
    tasks = {task for task in BRIDGE_COMMAND_TASKS if task is not asyncio.current_task() and not task.done()}
    for task in tasks:
        task.cancel()
    if tasks:
        _, pending = await asyncio.wait(tasks, timeout=3)
        if pending:
            logging.warning("Shutdown: %d command tasks did not stop in time", len(pending))


def on_klf_connection_state(connected, error):
    global KLF_STATE, LAST_KLF_ERROR
    if connected:
        authenticated = pyvlx is not None and pyvlx._setup_owner is not None
        if note_klf_runtime_success("reconnect", capture_klf_connection(), authenticated=authenticated):
            if RECOVERY_REQUESTED or RECOVERY_WAITING:
                clear_external_recovery("KLF connection restored")
    else:
        KLF_STATE = "klf_connecting" if error == "KLF reconnecting" else "klf_disconnected"
        LAST_KLF_ERROR = error
        # Initial/supervisor setup failures are counted by connect_pyvlx.
        # Failures of an implicit reconnect inside an active session must
        # hand control back to the supervisor, even while setup owns the lock.
        if (error != "KLF reconnecting" and KLF_SESSION_ACTIVE
                and pyvlx is not None and pyvlx._ever_connected
                and not api_powercycle_active()):
            note_klf_runtime_failure(PyVLXException(error), "connection")
            request_klf_reconnect(error)
        publish_bridge_status()


def api_powercycle_active():
    return API_POWERCYCLE_STATE in ("rebooting", "waiting", "reconnecting")

def api_recovery_has_priority():
    """Reserve the reconnect attempt and API boot phase before external escalation."""
    if not CFG["api_powercycle_enabled"] or RECOVERY_REQUESTED:
        return False
    if api_powercycle_active():
        return True
    if not KLF_RECOVERY.ever_connected:
        return False
    return ((pyvlx is not None and pyvlx._setup_owner is not None) or
            (KLF_RECOVERY.api_recovery_pending and
             KLF_RECOVERY.boot_until > asyncio.get_running_loop().time()))

def publish_api_powercycle_status():
    prefix = f"{CFG['root_topic']}/recovery/api_powercycle"
    codes = {"idle": 0, "rebooting": 1, "waiting": 2, "reconnecting": 3,
             "completed": 4, "failed": 5, "interrupted": 6, "recovered": 7, "disabled": 8}
    values = {**API_POWERCYCLE_HISTORY, "state": API_POWERCYCLE_STATE,
              "state_code": codes.get(API_POWERCYCLE_STATE, 99),
              "active": "true" if api_powercycle_active() else "false",
              "active_code": int(api_powercycle_active()),
              "enabled": "true" if CFG["api_powercycle_enabled"] else "false",
              "detail": API_POWERCYCLE_DETAIL}
    for key, value in values.items():
        mqtt_publish_if_changed(f"{prefix}/{key}", value, qos=1, retain=True)

def on_api_powercycle_state(state, detail):
    global API_POWERCYCLE_STATE, API_POWERCYCLE_DETAIL
    API_POWERCYCLE_STATE = state
    API_POWERCYCLE_DETAIL = detail
    if state == "rebooting":
        RECOVERY_NOTICES.stage("api_attempt")
    elif state == "completed":
        RECOVERY_NOTICES.stage("api")
    elif state == "recovered":
        RECOVERY_NOTICES.stage("api_unconfirmed")
    now = datetime.now(timezone.utc).isoformat()
    if state == "rebooting":
        API_POWERCYCLE_HISTORY["last_request_at"] = now
    if state == "completed":
        API_POWERCYCLE_HISTORY["last_completed_at"] = now
        API_POWERCYCLE_HISTORY["completed_count"] += 1
    if state in ("completed", "failed", "interrupted", "recovered"):
        API_POWERCYCLE_HISTORY["last_result"] = state
    log = logging.warning if state in ("failed", "interrupted") else logging.info
    log("KLF API power-cycle: state=%s detail=%s", state, detail)
    try:
        temporary_path = API_POWERCYCLE_HISTORY_PATH + ".tmp"
        with open(temporary_path, "w", encoding="utf-8") as history_file:
            json.dump(API_POWERCYCLE_HISTORY, history_file)
        os.replace(temporary_path, API_POWERCYCLE_HISTORY_PATH)
    except OSError:
        logging.warning("Could not save API power-cycle history")
    publish_api_powercycle_status()
    publish_bridge_status()

NOTIFICATION_WAKE = asyncio.Event()


async def deliver_recovery_notification(payload):
    process = None
    try:
        helper = os.path.join(os.path.dirname(os.path.abspath(__file__)), "notify_recovery.pl")
        process = await asyncio.create_subprocess_exec(
            "perl", "-I/opt/loxberry/libs/perllib", helper,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        async with asyncio.timeout(10):
            _, errors = await process.communicate(json.dumps(payload).encode("utf-8"))
        if process.returncode:
            logging.warning("LoxBerry recovery notification failed (exit=%s): %s",
                            process.returncode, errors.decode(errors="replace")[:300])
            return False
        else:
            logging.info("LoxBerry recovery notification submitted: result=%s path=%s",
                         payload["result"], payload["path"])
            return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logging.warning("LoxBerry recovery notification could not be delivered: %s", exc)
        return False
    finally:
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


def queue_recovery_notification(payload):
    NOTIFICATION_WAKE.set()


async def recovery_notification_worker():
    """Retry persisted outcomes serially without delaying gateway recovery."""
    while True:
        NOTIFICATION_WAKE.clear()
        payload = RECOVERY_NOTICES.pending()
        if payload is not None:
            if await deliver_recovery_notification(payload):
                if RECOVERY_NOTICES.acknowledge(payload):
                    continue
        try:
            await asyncio.wait_for(NOTIFICATION_WAKE.wait(), timeout=60)
        except asyncio.TimeoutError:
            pass


RECOVERY_NOTICES = RecoveryNotices(
    enabled=CFG["recovery_notifications_enabled"], emit=queue_recovery_notification,
    history_path="/opt/loxberry/data/plugins/vlx2mqtt/recovery_notifications.json",
)


def record_recovery_failure():
    """Only report exhaustion of the enabled recovery chain, not a failed stage."""
    if (CFG.get("api_powercycle_enabled", False) and KLF_RECOVERY.ever_connected
            and RECONNECT_EVENT is not None and RECONNECT_EVENT.is_set()):
        return
    if api_powercycle_active():
        return
    if (KLF_RECOVERY.api_recovery_pending
            and KLF_RECOVERY.boot_until > asyncio.get_running_loop().time()):
        return
    if CFG["external_recovery_enabled"]:
        final = RECOVERY_REQUESTED and not external_recovery_grace_active()
    else:
        final = KLF_REFUSED_COUNT >= int(CFG["external_recovery_threshold"])
    RECOVERY_NOTICES.failure(final=final)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Interrupted by user, exiting")
    except Exception:
        logging.exception("Fatal error in main")
