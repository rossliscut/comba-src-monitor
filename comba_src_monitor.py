#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Comba SRC monitor: network-loss alarm and e-stop QR audio for Seer SRC1000.

Single-file, Python 3.6+ standard library only.

Typical usage on the controller::

    python3 comba_src_monitor.py run --server-ip 192.168.1.10
    python3 comba_src_monitor.py upload-audio --file qr_read_success.wav --name qr_read_success
    python3 comba_src_monitor.py test-audio --name qr_read_success
    python3 comba_src_monitor.py check --server-ip 192.168.1.10
"""
from __future__ import print_function

import argparse
import copy
import json
import logging
import logging.handlers
import math
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time


VERSION = "1.0.0"
LOGGER_NAME = "comba_src_monitor"

# Robokit TCP framing
SYNC_BYTE = 0x5A
PROTO_VERSION = 0x01
HEADER_SIZE = 16
HEADER_STRUCT = struct.Struct(">BBHIH6s")
RESERVED_BYTES = b"\x00" * 6
MAX_PAYLOAD_SIZE = 16 * 1024 * 1024
RESPONSE_TYPE_OFFSET = 10000

# Ports
DEFAULT_STATUS_PORT = 19204
DEFAULT_CONFIG_PORT = 19207
DEFAULT_OTHER_PORT = 19210

# Status API
API_STATUS_EMERGENCY = 1012  # 0x03F4 robot_status_emergency_req
API_STATUS_PGV = 1017        # 0x03F9 robot_status_pgv_req

# Config API
API_SET_ERROR = 4800         # 0x12C0 robot_config_seterror_req  -> Error 52900
API_CLEAR_ERROR = 4801       # 0x12C1 robot_config_clearerror_req
API_SET_WARNING = 4802       # 0x12C2 robot_config_setwarning_req -> Warning 54900
API_CLEAR_WARNING = 4803     # 0x12C3 robot_config_clearwarning_req

# Other API
API_PLAY_AUDIO = 6000        # 0x1770 robot_other_play_audio_req
API_STOP_AUDIO = 6012        # 0x177C robot_other_stop_audio_req
API_UPLOAD_AUDIO = 6030      # 0x178E robot_other_upload_audio_req

ERROR_CODE_NETWORK = 52900
WARNING_CODE_NETWORK = 54900

AUDIO_NAME_MAX_BYTES = 20
AUDIO_NAME_RE = re.compile(r"^[A-Za-z0-9_\-()\[\]<> ]+$")
ASCII_MSG_RE = re.compile(r"^[\x20-\x7E]+$")

DEFAULT_CONFIG = {
    "src_host": "127.0.0.1",
    "status_port": DEFAULT_STATUS_PORT,
    "config_port": DEFAULT_CONFIG_PORT,
    "other_port": DEFAULT_OTHER_PORT,
    "socket_timeout_sec": 3.0,
    "log_file": "comba_src_monitor.log",
    "log_level": "INFO",
    "log_max_bytes": 1048576,
    "log_backup_count": 5,
    "network": {
        "enabled": True,
        "server_ip": "192.168.1.100",
        "ping_interval_sec": 1.0,
        "ping_timeout_sec": 1.0,
        "fail_threshold": 5,
        "recover_threshold": 3,
        "alarm_level": "error",
        "error_msg": "Network disconnected",
        "auto_clear": True,
    },
    "qr": {
        "enabled": True,
        "qr_poll_interval_sec": 0.25,
        "device_addresses": [],
        "qr_audio_name": "qr_read_success",
        "leave_debounce_polls": 3,
        "play_cooldown_sec": 1.0,
    },
}


class MonitorError(Exception):
    """Base error for this service."""


class ConfigError(MonitorError):
    """Invalid configuration."""


class ProtocolError(MonitorError):
    """Malformed Robokit frame."""


class RobokitError(MonitorError):
    """Robokit request failed or returned a non-zero ret_code."""


def get_logger():
    return logging.getLogger(LOGGER_NAME)


# ---------------------------------------------------------------------------
# Framing
# ---------------------------------------------------------------------------

def pack_frame(seq, api_type, payload=b""):
    """Pack a 16-byte big-endian Robokit header plus payload."""
    if payload is None:
        payload = b""
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    if not isinstance(payload, (bytes, bytearray)):
        raise ProtocolError("payload must be bytes")
    payload = bytes(payload)
    if len(payload) > MAX_PAYLOAD_SIZE:
        raise ProtocolError("payload too large: %s" % len(payload))
    header = HEADER_STRUCT.pack(
        SYNC_BYTE,
        PROTO_VERSION,
        int(seq) & 0xFFFF,
        len(payload),
        int(api_type) & 0xFFFF,
        RESERVED_BYTES,
    )
    return header + payload


def unpack_header(data):
    """Unpack a 16-byte header into a dict.

    Returns keys: sync, version, number, length, type, reserved.
    """
    if data is None or len(data) < HEADER_SIZE:
        raise ProtocolError("header too short: %s" % (0 if data is None else len(data)))
    sync, version, number, length, api_type, reserved = HEADER_STRUCT.unpack(
        data[:HEADER_SIZE]
    )
    if sync != SYNC_BYTE:
        raise ProtocolError("bad sync byte: 0x%02X" % sync)
    if version != PROTO_VERSION:
        raise ProtocolError("unsupported protocol version: 0x%02X" % version)
    if length > MAX_PAYLOAD_SIZE:
        raise ProtocolError("payload length too large: %s" % length)
    return {
        "sync": sync,
        "version": version,
        "number": number,
        "length": length,
        "type": api_type,
        "reserved": reserved,
    }


def recv_exact(sock, nbytes):
    """Read exactly nbytes from sock, handling partial TCP reads."""
    if nbytes < 0:
        raise ProtocolError("negative read size")
    if nbytes == 0:
        return b""
    chunks = []
    remaining = nbytes
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise ProtocolError("connection closed while reading %s bytes" % nbytes)
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def encode_json_payload(obj):
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":")).encode("utf-8")


def decode_json_payload(payload):
    if not payload:
        return {}
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtocolError("response is not UTF-8 JSON: %s" % exc)
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ProtocolError("invalid JSON response: %s" % exc)
    if not isinstance(data, dict):
        raise ProtocolError("JSON response must be an object")
    return data


def validate_audio_name(name):
    """Validate SRC audio name: no extension, allowed charset, <= 20 bytes."""
    if name is None:
        raise ConfigError("audio name is required")
    if not isinstance(name, str):
        name = str(name)
    name = name.strip()
    if not name:
        raise ConfigError("audio name is empty")
    lower = name.lower()
    if lower.endswith(".wav") or ".wav" in lower:
        raise ConfigError("audio name must not include .wav: %s" % name)
    encoded = name.encode("ascii", "strict") if _is_ascii(name) else None
    if encoded is None:
        raise ConfigError("audio name must be ASCII: %s" % name)
    if len(encoded) > AUDIO_NAME_MAX_BYTES:
        raise ConfigError(
            "audio name longer than %s bytes: %s" % (AUDIO_NAME_MAX_BYTES, name)
        )
    if AUDIO_NAME_RE.match(name) is None:
        raise ConfigError(
            "audio name contains invalid characters: %s "
            "(allowed: a-zA-Z0-9_-()[]<> and space)" % name
        )
    return name


def encode_audio_name_field(name):
    """Return the 20-byte NUL-padded ASCII name used by API 6030."""
    name = validate_audio_name(name)
    raw = name.encode("ascii")
    return raw + (b"\x00" * (AUDIO_NAME_MAX_BYTES - len(raw)))


def encode_upload_payload(wav_bytes, name):
    """Build 6030 body: raw WAV bytes + 20-byte name field."""
    if wav_bytes is None:
        raise RobokitError("WAV data is empty")
    if isinstance(wav_bytes, str):
        raise RobokitError("WAV data must be bytes")
    wav_bytes = bytes(wav_bytes)
    if len(wav_bytes) < 12 or wav_bytes[0:4] != b"RIFF" or wav_bytes[8:12] != b"WAVE":
        raise RobokitError("file is not a RIFF/WAVE file")
    return wav_bytes + encode_audio_name_field(name)


def validate_ascii_message(msg, field_name="error_msg"):
    if msg is None:
        raise ConfigError("%s is required" % field_name)
    if not isinstance(msg, str):
        msg = str(msg)
    msg = msg.strip()
    if not msg:
        raise ConfigError("%s is empty" % field_name)
    if not _is_ascii(msg) or ASCII_MSG_RE.match(msg) is None:
        raise ConfigError("%s must be English ASCII printable text" % field_name)
    return msg


def _is_ascii(text):
    try:
        text.encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


def _as_bool(value, field_name):
    if isinstance(value, bool):
        return value
    raise ConfigError("%s must be a boolean" % field_name)


def _as_positive_number(value, field_name, allow_zero=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError("%s must be a number" % field_name)
    number = float(value)
    if math.isnan(number) or math.isinf(number):
        raise ConfigError("%s must be a finite number" % field_name)
    if allow_zero:
        if number < 0:
            raise ConfigError("%s must be >= 0" % field_name)
    else:
        if number <= 0:
            raise ConfigError("%s must be > 0" % field_name)
    return number


def _as_positive_int(value, field_name):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError("%s must be an integer" % field_name)
    if value <= 0:
        raise ConfigError("%s must be > 0" % field_name)
    return value


def _as_port(value, field_name):
    port = _as_positive_int(value, field_name)
    if port > 65535:
        raise ConfigError("%s must be <= 65535" % field_name)
    return port


def _deep_merge(base, overlay):
    result = copy.deepcopy(base)
    if not overlay:
        return result
    for key, value in overlay.items():
        if (
            key in result
            and isinstance(result[key], dict)
            and isinstance(value, dict)
        ):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def default_config():
    return copy.deepcopy(DEFAULT_CONFIG)


def load_config(path=None):
    """Load defaults, optionally overlay a JSON file, then validate."""
    cfg = default_config()
    if path:
        if not os.path.isfile(path):
            raise ConfigError("config file not found: %s" % path)
        try:
            with open(path, "r") as fh:
                loaded = json.load(fh)
        except ValueError as exc:
            raise ConfigError("invalid JSON in %s: %s" % (path, exc))
        except OSError as exc:
            raise ConfigError("cannot read %s: %s" % (path, exc))
        if not isinstance(loaded, dict):
            raise ConfigError("config root must be a JSON object")
        cfg = _deep_merge(cfg, loaded)
    return validate_config(cfg)


def validate_config(cfg):
    if not isinstance(cfg, dict):
        raise ConfigError("config must be an object")
    cfg = _deep_merge(DEFAULT_CONFIG, cfg)

    host = cfg.get("src_host")
    if not isinstance(host, str) or not host.strip():
        raise ConfigError("src_host must be a non-empty string")
    cfg["src_host"] = host.strip()
    cfg["status_port"] = _as_port(cfg.get("status_port"), "status_port")
    cfg["config_port"] = _as_port(cfg.get("config_port"), "config_port")
    cfg["other_port"] = _as_port(cfg.get("other_port"), "other_port")
    cfg["socket_timeout_sec"] = _as_positive_number(
        cfg.get("socket_timeout_sec"), "socket_timeout_sec"
    )

    log_file = cfg.get("log_file")
    if log_file is None:
        log_file = ""
    if not isinstance(log_file, str):
        raise ConfigError("log_file must be a string")
    cfg["log_file"] = log_file

    level = cfg.get("log_level", "INFO")
    if not isinstance(level, str) or level.upper() not in (
        "DEBUG",
        "INFO",
        "WARNING",
        "ERROR",
        "CRITICAL",
    ):
        raise ConfigError("log_level must be DEBUG/INFO/WARNING/ERROR/CRITICAL")
    cfg["log_level"] = level.upper()
    cfg["log_max_bytes"] = _as_positive_int(cfg.get("log_max_bytes"), "log_max_bytes")
    cfg["log_backup_count"] = _as_positive_int(
        cfg.get("log_backup_count"), "log_backup_count"
    )

    network = cfg.get("network")
    if not isinstance(network, dict):
        raise ConfigError("network must be an object")
    network["enabled"] = _as_bool(network.get("enabled"), "network.enabled")
    server_ip = network.get("server_ip")
    if not isinstance(server_ip, str) or not server_ip.strip():
        raise ConfigError("network.server_ip must be a non-empty string")
    network["server_ip"] = server_ip.strip()
    network["ping_interval_sec"] = _as_positive_number(
        network.get("ping_interval_sec"), "network.ping_interval_sec"
    )
    network["ping_timeout_sec"] = _as_positive_number(
        network.get("ping_timeout_sec"), "network.ping_timeout_sec"
    )
    network["fail_threshold"] = _as_positive_int(
        network.get("fail_threshold"), "network.fail_threshold"
    )
    network["recover_threshold"] = _as_positive_int(
        network.get("recover_threshold"), "network.recover_threshold"
    )
    alarm_level = network.get("alarm_level")
    if alarm_level not in ("error", "warning"):
        raise ConfigError("network.alarm_level must be 'error' or 'warning'")
    network["error_msg"] = validate_ascii_message(
        network.get("error_msg"), "network.error_msg"
    )
    network["auto_clear"] = _as_bool(network.get("auto_clear"), "network.auto_clear")

    qr = cfg.get("qr")
    if not isinstance(qr, dict):
        raise ConfigError("qr must be an object")
    qr["enabled"] = _as_bool(qr.get("enabled"), "qr.enabled")
    qr["qr_poll_interval_sec"] = _as_positive_number(
        qr.get("qr_poll_interval_sec"), "qr.qr_poll_interval_sec"
    )
    addresses = qr.get("device_addresses")
    if addresses is None:
        addresses = []
    if not isinstance(addresses, list):
        raise ConfigError("qr.device_addresses must be a list")
    normalized = []
    for item in addresses:
        if isinstance(item, bool) or not isinstance(item, (int, str)):
            raise ConfigError("qr.device_addresses items must be int or string")
        text = str(item).strip()
        if not text:
            raise ConfigError("qr.device_addresses contains an empty value")
        normalized.append(text)
    qr["device_addresses"] = normalized
    qr["qr_audio_name"] = validate_audio_name(qr.get("qr_audio_name"))
    qr["leave_debounce_polls"] = _as_positive_int(
        qr.get("leave_debounce_polls"), "qr.leave_debounce_polls"
    )
    qr["play_cooldown_sec"] = _as_positive_number(
        qr.get("play_cooldown_sec"), "qr.play_cooldown_sec", allow_zero=True
    )
    cfg["network"] = network
    cfg["qr"] = qr
    return cfg


def apply_cli_overrides(cfg, args):
    """Apply optional CLI overrides onto a validated config dict."""
    cfg = copy.deepcopy(cfg)
    mapping = (
        ("src_host", "src_host"),
        ("status_port", "status_port"),
        ("config_port", "config_port"),
        ("other_port", "other_port"),
        ("socket_timeout_sec", "socket_timeout_sec"),
        ("log_file", "log_file"),
        ("log_level", "log_level"),
    )
    for attr, key in mapping:
        value = getattr(args, attr, None)
        if value is not None:
            cfg[key] = value
    if getattr(args, "server_ip", None) is not None:
        cfg["network"]["server_ip"] = args.server_ip
    if getattr(args, "audio_name", None) is not None:
        cfg["qr"]["qr_audio_name"] = args.audio_name
    return validate_config(cfg)


# ---------------------------------------------------------------------------
# Robokit client
# ---------------------------------------------------------------------------

class RobokitClient(object):
    """Resilient Robokit TCP client with per-port sockets and reconnect."""

    def __init__(
        self,
        host,
        status_port=DEFAULT_STATUS_PORT,
        config_port=DEFAULT_CONFIG_PORT,
        other_port=DEFAULT_OTHER_PORT,
        timeout=3.0,
    ):
        self.host = host
        self.status_port = int(status_port)
        self.config_port = int(config_port)
        self.other_port = int(other_port)
        self.timeout = float(timeout)
        self._seq = 0
        self._seq_lock = threading.Lock()
        self._socks = {}
        self._port_locks = {
            self.status_port: threading.Lock(),
            self.config_port: threading.Lock(),
            self.other_port: threading.Lock(),
        }
        self._global_lock = threading.Lock()

    def close(self):
        with self._global_lock:
            ports = list(self._socks.keys())
        for port in ports:
            self._close_port(port)

    def _next_seq(self):
        with self._seq_lock:
            self._seq = (self._seq + 1) & 0xFFFF
            if self._seq == 0:
                self._seq = 1
            return self._seq

    def _lock_for(self, port):
        lock = self._port_locks.get(port)
        if lock is None:
            with self._global_lock:
                lock = self._port_locks.get(port)
                if lock is None:
                    lock = threading.Lock()
                    self._port_locks[port] = lock
        return lock

    def _close_port(self, port):
        sock = None
        with self._global_lock:
            sock = self._socks.pop(port, None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass

    def _connect(self, port):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect((self.host, port))
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
            raise
        with self._global_lock:
            old = self._socks.pop(port, None)
            self._socks[port] = sock
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        return sock

    def _get_sock(self, port):
        with self._global_lock:
            sock = self._socks.get(port)
        if sock is not None:
            return sock
        return self._connect(port)

    def request(self, port, api_type, payload=b"", expect_json=True):
        """Send one request and return decoded JSON or raw payload bytes."""
        frame_payload = payload if payload is not None else b""
        last_error = None
        lock = self._lock_for(port)
        with lock:
            for attempt in range(2):
                seq = self._next_seq()
                frame = pack_frame(seq, api_type, frame_payload)
                try:
                    sock = self._get_sock(port)
                    sock.settimeout(self.timeout)
                    sock.sendall(frame)
                    header_bytes = recv_exact(sock, HEADER_SIZE)
                    header = unpack_header(header_bytes)
                    body = recv_exact(sock, header["length"])
                    expected = (int(api_type) + RESPONSE_TYPE_OFFSET) & 0xFFFF
                    if header["type"] != expected:
                        raise ProtocolError(
                            "unexpected response type %s for request %s (expected %s)"
                            % (header["type"], api_type, expected)
                        )
                    if header["number"] != seq:
                        get_logger().warning(
                            "sequence mismatch: sent %s got %s", seq, header["number"]
                        )
                    if not expect_json:
                        return body
                    data = decode_json_payload(body)
                    ret_code = data.get("ret_code", 0)
                    if ret_code not in (0, None):
                        raise RobokitError(
                            "API %s failed ret_code=%s err_msg=%s"
                            % (api_type, ret_code, data.get("err_msg", ""))
                        )
                    return data
                except RobokitError:
                    raise
                except Exception as exc:
                    last_error = exc
                    self._close_port(port)
                    if attempt == 0:
                        get_logger().warning(
                            "SRC %s:%s API %s failed (%s); reconnecting",
                            self.host,
                            port,
                            api_type,
                            exc,
                        )
                        continue
                    break
        raise RobokitError(
            "API %s on %s:%s failed: %s" % (api_type, self.host, port, last_error)
        )

    def request_json(self, port, api_type, obj=None):
        payload = b"" if obj is None else encode_json_payload(obj)
        return self.request(port, api_type, payload, expect_json=True)

    def status_emergency(self):
        return self.request_json(self.status_port, API_STATUS_EMERGENCY, None)

    def status_pgv(self):
        return self.request_json(self.status_port, API_STATUS_PGV, None)

    def set_error(self, msg):
        msg = validate_ascii_message(msg, "msg")
        return self.request_json(self.config_port, API_SET_ERROR, {"msg": msg})

    def clear_error(self):
        return self.request_json(self.config_port, API_CLEAR_ERROR, None)

    def set_warning(self, msg):
        msg = validate_ascii_message(msg, "msg")
        return self.request_json(self.config_port, API_SET_WARNING, {"msg": msg})

    def clear_warning(self):
        return self.request_json(self.config_port, API_CLEAR_WARNING, None)

    def play_audio(self, name, loop=False):
        name = validate_audio_name(name)
        return self.request_json(
            self.other_port, API_PLAY_AUDIO, {"name": name, "loop": bool(loop)}
        )

    def stop_audio(self):
        return self.request_json(self.other_port, API_STOP_AUDIO, None)

    def upload_audio(self, name, wav_bytes):
        payload = encode_upload_payload(wav_bytes, name)
        return self.request(self.other_port, API_UPLOAD_AUDIO, payload, expect_json=True)

    def upload_audio_file(self, path, name=None):
        if not os.path.isfile(path):
            raise RobokitError("WAV file not found: %s" % path)
        with open(path, "rb") as fh:
            wav_bytes = fh.read()
        if not name:
            base = os.path.basename(path)
            if base.lower().endswith(".wav"):
                base = base[:-4]
            name = base
        return self.upload_audio(name, wav_bytes)


def client_from_config(cfg):
    return RobokitClient(
        host=cfg["src_host"],
        status_port=cfg["status_port"],
        config_port=cfg["config_port"],
        other_port=cfg["other_port"],
        timeout=cfg["socket_timeout_sec"],
    )


# ---------------------------------------------------------------------------
# Ping
# ---------------------------------------------------------------------------

def ping_host(host, timeout_sec):
    """Return True if one ICMP echo succeeds. Uses the system ping binary."""
    timeout_sec = float(timeout_sec)
    wait_arg = str(max(1, int(math.ceil(timeout_sec))))
    commands = [
        ["ping", "-c", "1", "-W", wait_arg, host],
        ["ping", "-c", "1", "-w", wait_arg, host],
    ]
    last_exc = None
    for cmd in commands:
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.time() + timeout_sec + 2.0
            while proc.poll() is None:
                if time.time() >= deadline:
                    proc.kill()
                    proc.wait()
                    return False
                time.sleep(0.05)
            return proc.returncode == 0
        except OSError as exc:
            last_exc = exc
            continue
    if last_exc is not None:
        get_logger().error("ping command failed: %s", last_exc)
    return False


# ---------------------------------------------------------------------------
# Network monitor
# ---------------------------------------------------------------------------

class NetworkMonitor(object):
    """Ping a server and raise/clear SRC Error 52900 (or Warning 54900)."""

    def __init__(self, cfg, client, ping_fn=None, clock=None):
        self.cfg = cfg
        self.client = client
        self.ping_fn = ping_fn if ping_fn is not None else ping_host
        self.clock = clock if clock is not None else time.time
        net = cfg["network"]
        self.server_ip = net["server_ip"]
        self.interval = float(net["ping_interval_sec"])
        self.timeout = float(net["ping_timeout_sec"])
        self.fail_threshold = int(net["fail_threshold"])
        self.recover_threshold = int(net["recover_threshold"])
        self.alarm_level = net["alarm_level"]
        self.error_msg = net["error_msg"]
        self.auto_clear = bool(net["auto_clear"])
        self.fail_count = 0
        self.success_count = 0
        self.alarm_latched = False
        self.last_ping_ok = None

    def _raise_alarm(self):
        if self.alarm_level == "warning":
            self.client.set_warning(self.error_msg)
        else:
            self.client.set_error(self.error_msg)

    def _clear_alarm(self):
        if self.alarm_level == "warning":
            self.client.clear_warning()
        else:
            self.client.clear_error()

    def step(self):
        """Run one ping cycle. Returns the ping boolean."""
        log = get_logger()
        ok = bool(self.ping_fn(self.server_ip, self.timeout))
        self.last_ping_ok = ok
        if ok:
            self.success_count += 1
            self.fail_count = 0
            log.debug(
                "ping %s ok (%s/%s)",
                self.server_ip,
                self.success_count,
                self.recover_threshold,
            )
            if (
                self.alarm_latched
                and self.auto_clear
                and self.success_count >= self.recover_threshold
            ):
                try:
                    self._clear_alarm()
                    self.alarm_latched = False
                    log.info(
                        "network recovered; cleared %s alarm",
                        "warning 54900" if self.alarm_level == "warning" else "error 52900",
                    )
                except Exception as exc:
                    log.error("failed to clear network alarm: %s", exc)
        else:
            self.fail_count += 1
            self.success_count = 0
            log.debug(
                "ping %s failed (%s/%s)",
                self.server_ip,
                self.fail_count,
                self.fail_threshold,
            )
            if self.fail_count >= self.fail_threshold and not self.alarm_latched:
                try:
                    self._raise_alarm()
                    self.alarm_latched = True
                    log.warning(
                        "network down; raised %s alarm (%s)",
                        "warning 54900" if self.alarm_level == "warning" else "error 52900",
                        self.error_msg,
                    )
                except Exception as exc:
                    log.error("failed to raise network alarm, will retry: %s", exc)
        return ok

    def run(self, stop_event):
        log = get_logger()
        log.info(
            "network monitor started: ping %s every %.3fs, fail_threshold=%s, recover_threshold=%s, auto_clear=%s, level=%s",
            self.server_ip,
            self.interval,
            self.fail_threshold,
            self.recover_threshold,
            self.auto_clear,
            self.alarm_level,
        )
        while not stop_event.is_set():
            started = self.clock()
            try:
                self.step()
            except Exception as exc:
                log.exception("network monitor step failed: %s", exc)
            elapsed = self.clock() - started
            remaining = self.interval - elapsed
            if remaining > 0:
                stop_event.wait(remaining)
        log.info("network monitor stopped")


# ---------------------------------------------------------------------------
# QR monitor
# ---------------------------------------------------------------------------

def pgv_is_valid_tag(item):
    """Return True if a PGV item currently sees a valid QR tag."""
    if not isinstance(item, dict):
        return False
    if "is_DMT_detected" in item:
        return bool(item.get("is_DMT_detected"))
    tag_value = item.get("tag_value")
    if tag_value is None:
        return False
    return str(tag_value).strip() != ""


def select_active_tag(pgv_payload, device_addresses):
    """Pick a stable identity for the currently detected tag, or None.

    Identity is a tuple of (device_address, tag_value) pairs so a change of
    tag or reader is treated as a new read.
    """
    pgvs = []
    if isinstance(pgv_payload, dict):
        raw = pgv_payload.get("pgvs")
        if isinstance(raw, list):
            pgvs = raw
    allowed = None
    if device_addresses:
        allowed = set(str(x) for x in device_addresses)
    detected = []
    for item in pgvs:
        if not isinstance(item, dict):
            continue
        addr = item.get("device_address")
        if allowed is not None and str(addr) not in allowed:
            continue
        if not pgv_is_valid_tag(item):
            continue
        tag_value = item.get("tag_value")
        detected.append((str(addr), "" if tag_value is None else str(tag_value)))
    if not detected:
        return None
    detected.sort()
    return tuple(detected)


class QrMonitor(object):
    """Play QR success audio on rising-edge tag reads while physical e-stop is on."""

    def __init__(self, cfg, client, clock=None):
        self.cfg = cfg
        self.client = client
        self.clock = clock if clock is not None else time.time
        qr = cfg["qr"]
        self.interval = float(qr["qr_poll_interval_sec"])
        self.device_addresses = list(qr["device_addresses"])
        self.audio_name = qr["qr_audio_name"]
        self.leave_debounce_polls = int(qr["leave_debounce_polls"])
        self.play_cooldown_sec = float(qr["play_cooldown_sec"])
        self.holding_tag = None
        self.absent_polls = 0
        self.last_play_ts = 0.0
        self.pending_tag = None
        self.estop_active = False
        self.last_emergency = None

    def reset_session(self):
        self.holding_tag = None
        self.absent_polls = 0
        self.pending_tag = None

    def _cooldown_ok(self, now):
        if self.play_cooldown_sec <= 0:
            return True
        if self.last_play_ts <= 0:
            return True
        return (now - self.last_play_ts) >= self.play_cooldown_sec

    def _play(self, tag, now):
        log = get_logger()
        try:
            self.client.play_audio(self.audio_name, loop=False)
            self.last_play_ts = now
            self.pending_tag = None
            log.info("QR read success, played audio '%s' for tag %s", self.audio_name, tag)
            return True
        except Exception as exc:
            self.pending_tag = tag
            log.error("failed to play QR audio: %s", exc)
            return False

    def _maybe_announce(self, tag, now):
        if self.pending_tag is not None and self.pending_tag != tag:
            self.pending_tag = tag
        if not self._cooldown_ok(now):
            self.pending_tag = tag
            get_logger().debug("QR play deferred by cooldown for tag %s", tag)
            return False
        return self._play(tag, now)

    def step(self):
        """Poll 1012/1017 once and maybe play audio. Returns current tag or None."""
        log = get_logger()
        now = self.clock()
        emergency_info = self.client.status_emergency()
        emergency = bool(emergency_info.get("emergency"))
        self.last_emergency = emergency

        if not emergency:
            if self.estop_active:
                log.info("physical e-stop released; QR announce paused")
            self.estop_active = False
            self.reset_session()
            return None

        if not self.estop_active:
            log.info("physical e-stop active; QR announce enabled")
            self.estop_active = True
            self.reset_session()

        pgv_info = self.client.status_pgv()
        tag = select_active_tag(pgv_info, self.device_addresses)

        if tag is not None:
            self.absent_polls = 0
            if self.holding_tag is None:
                self._maybe_announce(tag, now)
                self.holding_tag = tag
            elif tag != self.holding_tag:
                self._maybe_announce(tag, now)
                self.holding_tag = tag
            elif self.pending_tag == tag:
                self._maybe_announce(tag, now)
            return tag

        if self.holding_tag is not None:
            self.absent_polls += 1
            if self.absent_polls >= self.leave_debounce_polls:
                log.info("left QR tag %s after %s polls", self.holding_tag, self.absent_polls)
                self.holding_tag = None
                self.absent_polls = 0
                self.pending_tag = None
        return None

    def run(self, stop_event):
        log = get_logger()
        log.info(
            "QR monitor started: poll every %.3fs, audio='%s', debounce=%s, cooldown=%.3fs, devices=%s",
            self.interval,
            self.audio_name,
            self.leave_debounce_polls,
            self.play_cooldown_sec,
            self.device_addresses or "all",
        )
        while not stop_event.is_set():
            started = self.clock()
            try:
                self.step()
            except Exception as exc:
                log.error("QR monitor step failed: %s", exc)
            elapsed = self.clock() - started
            remaining = self.interval - elapsed
            if remaining > 0:
                stop_event.wait(remaining)
        log.info("QR monitor stopped")


# ---------------------------------------------------------------------------
# Logging / runtime
# ---------------------------------------------------------------------------

def setup_logging(cfg, console=True):
    log = get_logger()
    log.handlers = []
    log.setLevel(getattr(logging, cfg.get("log_level", "INFO")))
    log.propagate = False
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(threadName)s %(message)s"
    )
    if console:
        stream = logging.StreamHandler(sys.stdout)
        stream.setFormatter(formatter)
        log.addHandler(stream)
    log_file = cfg.get("log_file") or ""
    if log_file:
        log_dir = os.path.dirname(os.path.abspath(log_file))
        if log_dir and not os.path.isdir(log_dir):
            os.makedirs(log_dir)
        handler = logging.handlers.RotatingFileHandler(
            log_file,
            maxBytes=int(cfg.get("log_max_bytes", 1048576)),
            backupCount=int(cfg.get("log_backup_count", 5)),
        )
        handler.setFormatter(formatter)
        log.addHandler(handler)
    return log


def check_tcp_port(host, port, timeout):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        return True, ""
    except Exception as exc:
        return False, str(exc)
    finally:
        try:
            sock.close()
        except Exception:
            pass


def run_service(cfg):
    log = setup_logging(cfg, console=True)
    log.info("comba_src_monitor %s starting", VERSION)
    log.info(
        "SRC %s status=%s config=%s other=%s",
        cfg["src_host"],
        cfg["status_port"],
        cfg["config_port"],
        cfg["other_port"],
    )
    client = client_from_config(cfg)
    stop_event = threading.Event()

    def _handle_signal(signum, _frame):
        log.info("received signal %s, shutting down", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    threads = []
    if cfg["network"]["enabled"]:
        monitor = NetworkMonitor(cfg, client)
        thread = threading.Thread(
            target=monitor.run, args=(stop_event,), name="net-monitor"
        )
        thread.daemon = True
        threads.append(thread)
    else:
        log.info("network monitor disabled")

    if cfg["qr"]["enabled"]:
        qr_monitor = QrMonitor(cfg, client)
        thread = threading.Thread(
            target=qr_monitor.run, args=(stop_event,), name="qr-monitor"
        )
        thread.daemon = True
        threads.append(thread)
    else:
        log.info("QR monitor disabled")

    if not threads:
        log.error("both network and QR monitors are disabled")
        client.close()
        return 2

    for thread in threads:
        thread.start()

    try:
        while not stop_event.is_set():
            stop_event.wait(0.5)
    except KeyboardInterrupt:
        stop_event.set()

    stop_event.set()
    for thread in threads:
        thread.join(timeout=5.0)
    client.close()
    log.info("comba_src_monitor stopped")
    return 0


def cmd_upload_audio(cfg, wav_path, name):
    setup_logging(cfg, console=True)
    client = client_from_config(cfg)
    try:
        result = client.upload_audio_file(wav_path, name=name)
        print("upload-audio ok: %s" % json.dumps(result, ensure_ascii=True))
        return 0
    finally:
        client.close()


def cmd_test_audio(cfg, name):
    setup_logging(cfg, console=True)
    client = client_from_config(cfg)
    try:
        audio_name = name or cfg["qr"]["qr_audio_name"]
        result = client.play_audio(audio_name, loop=False)
        print("test-audio ok: %s" % json.dumps(result, ensure_ascii=True))
        return 0
    finally:
        client.close()


def cmd_check(cfg):
    setup_logging(cfg, console=True)
    host = cfg["src_host"]
    timeout = cfg["socket_timeout_sec"]
    print("comba_src_monitor %s check" % VERSION)
    print("SRC host: %s" % host)
    all_ok = True
    ports = (
        ("status", cfg["status_port"]),
        ("config", cfg["config_port"]),
        ("other", cfg["other_port"]),
    )
    for label, port in ports:
        ok, err = check_tcp_port(host, port, timeout)
        if ok:
            print("port %s (%s): open" % (port, label))
        else:
            all_ok = False
            print("port %s (%s): closed (%s)" % (port, label, err))

    client = client_from_config(cfg)
    try:
        try:
            emergency = client.status_emergency()
            print("1012 emergency: %s" % json.dumps(emergency, ensure_ascii=True, sort_keys=True))
        except Exception as exc:
            all_ok = False
            print("1012 emergency: failed (%s)" % exc)
        try:
            pgv = client.status_pgv()
            print("1017 pgv: %s" % json.dumps(pgv, ensure_ascii=True, sort_keys=True))
        except Exception as exc:
            all_ok = False
            print("1017 pgv: failed (%s)" % exc)
    finally:
        client.close()

    server_ip = cfg["network"]["server_ip"]
    ping_ok = ping_host(server_ip, cfg["network"]["ping_timeout_sec"])
    print("ping %s: %s" % (server_ip, "ok" if ping_ok else "failed"))
    if not ping_ok:
        all_ok = False
    return 0 if all_ok else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _add_common_overrides(parser):
    parser.add_argument("--config", default=None, help="optional JSON config path")
    parser.add_argument("--src-host", dest="src_host", default=None, help="SRC IP, default 127.0.0.1")
    parser.add_argument("--server-ip", dest="server_ip", default=None, help="server IP to ping")
    parser.add_argument("--status-port", dest="status_port", type=int, default=None)
    parser.add_argument("--config-port", dest="config_port", type=int, default=None)
    parser.add_argument("--other-port", dest="other_port", type=int, default=None)
    parser.add_argument("--socket-timeout-sec", dest="socket_timeout_sec", type=float, default=None)
    parser.add_argument("--log-file", dest="log_file", default=None)
    parser.add_argument("--log-level", dest="log_level", default=None)


def build_parser():
    parser = argparse.ArgumentParser(
        description="Comba SRC1000 network/QR monitor (single file, stdlib only)."
    )
    parser.add_argument("--version", action="version", version="%(prog)s " + VERSION)
    sub = parser.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help="run network and QR monitors")
    _add_common_overrides(run_p)

    up_p = sub.add_parser("upload-audio", help="upload a WAV file to SRC via API 6030")
    _add_common_overrides(up_p)
    up_p.add_argument("--file", required=True, help="local WAV path")
    up_p.add_argument("--name", default=None, help="SRC audio name without .wav")

    test_p = sub.add_parser("test-audio", help="play SRC audio once via API 6000")
    _add_common_overrides(test_p)
    test_p.add_argument("--name", dest="audio_name", default=None, help="audio name without .wav")

    check_p = sub.add_parser("check", help="check SRC ports, 1012/1017, and one ping")
    _add_common_overrides(check_p)
    return parser


def load_runtime_config(args):
    cfg = load_config(getattr(args, "config", None))
    return apply_cli_overrides(cfg, args)


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 2
    try:
        cfg = load_runtime_config(args)
        if args.command == "run":
            return run_service(cfg)
        if args.command == "upload-audio":
            return cmd_upload_audio(cfg, args.file, args.name)
        if args.command == "test-audio":
            return cmd_test_audio(cfg, args.audio_name)
        if args.command == "check":
            return cmd_check(cfg)
        parser.print_help()
        return 2
    except ConfigError as exc:
        sys.stderr.write("config error: %s\n" % exc)
        return 2
    except MonitorError as exc:
        sys.stderr.write("error: %s\n" % exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
