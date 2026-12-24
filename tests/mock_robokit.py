# -*- coding: utf-8 -*-
"""Local mock Robokit TCP server for unit tests."""
from __future__ import print_function

import json
import socket
import threading
import time

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import comba_src_monitor as csm


class MockRobokitServer(object):
    def __init__(self, chunk_size=0, drop_after=0):
        self.chunk_size = int(chunk_size)
        self.drop_after = int(drop_after)
        self.lock = threading.Lock()
        self.calls = []
        self.emergency = {
            "emergency": False,
            "driver_emc": False,
            "soft_emc": False,
            "electric": True,
            "ret_code": 0,
        }
        self.pgv = {"pgvs": [], "ret_code": 0}
        self.error_msg = None
        self.warning_msg = None
        self.uploaded = []
        self.played = []
        self.fail_apis = set()
        self._socks = []
        self._threads = []
        self._stop = threading.Event()
        self.ports = {}
        self._request_count = 0

    def start(self):
        for name in ("status", "config", "other"):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", 0))
            sock.listen(8)
            sock.settimeout(0.2)
            port = sock.getsockname()[1]
            self.ports[name] = port
            self._socks.append(sock)
            thread = threading.Thread(
                target=self._serve, args=(sock, name), name="mock-" + name
            )
            thread.daemon = True
            thread.start()
            self._threads.append(thread)
        return self.ports

    def stop(self):
        self._stop.set()
        for sock in self._socks:
            try:
                sock.close()
            except Exception:
                pass
        for thread in self._threads:
            thread.join(timeout=1.0)

    def snapshot_calls(self):
        with self.lock:
            return list(self.calls)

    def calls_of(self, api_type):
        return [c for c in self.snapshot_calls() if c["type"] == api_type]

    def set_emergency(self, pressed):
        with self.lock:
            self.emergency["emergency"] = bool(pressed)

    def set_pgvs(self, pgvs):
        with self.lock:
            self.pgv = {"pgvs": list(pgvs), "ret_code": 0}

    def _serve(self, listen_sock, name):
        while not self._stop.is_set():
            try:
                conn, _addr = listen_sock.accept()
            except socket.timeout:
                continue
            except Exception:
                if self._stop.is_set():
                    break
                continue
            thread = threading.Thread(
                target=self._handle_conn, args=(conn, name), name="mock-conn"
            )
            thread.daemon = True
            thread.start()

    def _send(self, conn, data):
        if self.chunk_size and self.chunk_size > 0:
            offset = 0
            while offset < len(data):
                conn.sendall(data[offset : offset + self.chunk_size])
                offset += self.chunk_size
                time.sleep(0.001)
        else:
            conn.sendall(data)

    def _handle_conn(self, conn, name):
        conn.settimeout(2.0)
        handled = 0
        try:
            while not self._stop.is_set():
                try:
                    header_bytes = csm.recv_exact(conn, csm.HEADER_SIZE)
                except Exception:
                    break
                header = csm.unpack_header(header_bytes)
                payload = csm.recv_exact(conn, header["length"])
                api_type = header["type"]
                record = {
                    "port_name": name,
                    "type": api_type,
                    "number": header["number"],
                    "payload": payload,
                }
                with self.lock:
                    self.calls.append(record)
                    self._request_count += 1
                    count = self._request_count
                    fail = api_type in self.fail_apis
                if self.drop_after and count >= self.drop_after:
                    break
                if fail:
                    body = json.dumps(
                        {"ret_code": 1, "err_msg": "forced failure"}
                    ).encode("utf-8")
                else:
                    body = self._dispatch(api_type, payload)
                resp = csm.pack_frame(
                    header["number"], api_type + csm.RESPONSE_TYPE_OFFSET, body
                )
                self._send(conn, resp)
                handled += 1
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _dispatch(self, api_type, payload):
        with self.lock:
            if api_type == csm.API_STATUS_EMERGENCY:
                return json.dumps(self.emergency).encode("utf-8")
            if api_type == csm.API_STATUS_PGV:
                return json.dumps(self.pgv).encode("utf-8")
            if api_type == csm.API_SET_ERROR:
                data = json.loads(payload.decode("utf-8") or "{}")
                self.error_msg = data.get("msg")
                return json.dumps({"ret_code": 0}).encode("utf-8")
            if api_type == csm.API_CLEAR_ERROR:
                self.error_msg = None
                return json.dumps({"ret_code": 0}).encode("utf-8")
            if api_type == csm.API_SET_WARNING:
                data = json.loads(payload.decode("utf-8") or "{}")
                self.warning_msg = data.get("msg")
                return json.dumps({"ret_code": 0}).encode("utf-8")
            if api_type == csm.API_CLEAR_WARNING:
                self.warning_msg = None
                return json.dumps({"ret_code": 0}).encode("utf-8")
            if api_type == csm.API_PLAY_AUDIO:
                data = json.loads(payload.decode("utf-8") or "{}")
                self.played.append(data)
                return json.dumps({"ret_code": 0}).encode("utf-8")
            if api_type == csm.API_STOP_AUDIO:
                return json.dumps({"ret_code": 0}).encode("utf-8")
            if api_type == csm.API_UPLOAD_AUDIO:
                name_field = payload[-20:]
                wav = payload[:-20]
                name = name_field.split(b"\x00", 1)[0].decode("ascii")
                self.uploaded.append({"name": name, "wav": wav, "name_field": name_field})
                return json.dumps({"ret_code": 0}).encode("utf-8")
        return json.dumps({"ret_code": 0}).encode("utf-8")


def make_client(server, timeout=2.0):
    return csm.RobokitClient(
        host="127.0.0.1",
        status_port=server.ports["status"],
        config_port=server.ports["config"],
        other_port=server.ports["other"],
        timeout=timeout,
    )


def make_config(server, **overrides):
    cfg = csm.default_config()
    cfg["src_host"] = "127.0.0.1"
    cfg["status_port"] = server.ports["status"]
    cfg["config_port"] = server.ports["config"]
    cfg["other_port"] = server.ports["other"]
    cfg["socket_timeout_sec"] = 2.0
    cfg["log_file"] = ""
    cfg["network"]["server_ip"] = "127.0.0.1"
    cfg["network"]["fail_threshold"] = 3
    cfg["network"]["recover_threshold"] = 2
    cfg["network"]["ping_interval_sec"] = 0.05
    cfg["qr"]["leave_debounce_polls"] = 2
    cfg["qr"]["play_cooldown_sec"] = 0.0
    cfg["qr"]["qr_poll_interval_sec"] = 0.05
    for key, value in overrides.items():
        if key in ("network", "qr") and isinstance(value, dict):
            cfg[key].update(value)
        else:
            cfg[key] = value
    return csm.validate_config(cfg)
