#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HTTP API 测试：临时数据 + mock aria2，不接触真实 Motrix。"""

from __future__ import annotations

import json
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
PY = sys.executable
CALLS = []


class MockRpc(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        method = payload.get("method") or ""
        params = payload.get("params") or []
        args = params[1:] if len(params) > 1 else []
        CALLS.append({"method": method, "args": args})
        result = "OK"
        if method == "aria2.getVersion":
            result = {"version": "1.37.0", "enabledFeatures": []}
        elif method == "aria2.addUri":
            result = args[1].get("gid", "0123456789abcdef")
        body = json.dumps({"jsonrpc": "2.0", "id": payload.get("id"), "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def post(url: str, payload: dict):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def get(url: str):
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="motrix-retry-http-") as tmp:
        root = Path(tmp)
        data = root / "motrix"
        data.mkdir()
        rpc_port = free_port()
        api_port = free_port()
        save_dir = root / "downloads"
        save_dir.mkdir()
        (data / "settings.json").write_text(
            json.dumps(
                {
                    "engine.rpcPort": rpc_port,
                    "engine.rpcSecret": "testsecret",
                    "engine.split": 1,
                    "engine.maxConnectionPerServer": 1,
                    "app.defaultSaveDir": str(save_dir),
                    "proxy.enabled": False,
                }
            ),
            encoding="utf-8",
        )
        db = data / "motrix.db"
        con = sqlite3.connect(db)
        con.executescript(
            """
            CREATE TABLE tasks (
                motrix_id TEXT PRIMARY KEY, name TEXT, agg_status TEXT,
                error_code TEXT, error_message TEXT, final_path TEXT,
                final_name TEXT, save_dir TEXT, updated_at TEXT
            );
            CREATE TABLE task_instances (
                instance_id TEXT PRIMARY KEY, motrix_id TEXT, gid TEXT,
                uris TEXT, disk_path TEXT
            );
            """
        )
        con.execute(
            "INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?)",
            ("test-task-1", "file.bin", "error", "DL_SERVER_ERROR", "status=429",
             "", "file.bin", str(save_dir), "2026-01-01T00:00:00Z"),
        )
        con.execute(
            "INSERT INTO task_instances VALUES (?,?,?,?,?)",
            ("test-inst-1", "test-task-1", "0123456789abcdef",
             json.dumps(["https://example.com/file.bin"]), str(save_dir / "file.bin.motrix")),
        )
        con.commit()
        con.close()

        rpc = ThreadingHTTPServer(("127.0.0.1", rpc_port), MockRpc)
        threading.Thread(target=rpc.serve_forever, daemon=True).start()
        config = root / "config.json"
        config.write_text(
            json.dumps(
                {
                    "stateFile": str(root / "state.json"),
                    "logFile": str(root / "retry.log"),
                    "interval": 0,
                    "maxAttempts": 2,
                    "maxPerScan": 5,
                }
            ),
            encoding="utf-8",
        )
        proc = subprocess.Popen(
            [
                PY,
                str(PROJECT / "retry_service.py"),
                "--config",
                str(config),
                "--data-dir",
                str(data),
                "--port",
                str(api_port),
                "--log-level",
                "INFO",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
        base = f"http://127.0.0.1:{api_port}"
        try:
            for _ in range(50):
                try:
                    status, health = get(base + "/health")
                    if status == 200:
                        break
                except Exception:
                    time.sleep(0.2)
            else:
                print("service did not start")
                return 1
            print("HEALTH:", json.dumps(health, ensure_ascii=False))
            status, body = get(base + "/status")
            print("STATUS:", status, json.dumps(body, ensure_ascii=False))
            assert status == 200 and body["ok"]
            status, body = post(base + "/scan", {"source": "test"})
            print("SCAN:", status, json.dumps(body, ensure_ascii=False))
            assert status == 200 and body["ok"]
            status, body = post(base + "/retry", {"taskId": "test-task-1"})
            print("RETRY:", status, json.dumps(body, ensure_ascii=False))
            assert status == 200 and body["ok"]
            for _ in range(30):
                if any(c["method"] == "aria2.addUri" for c in CALLS):
                    break
                time.sleep(0.2)
            assert any(c["method"] == "aria2.removeDownloadResult" for c in CALLS)
            assert any(c["method"] == "aria2.addUri" for c in CALLS)
            print("HTTP API OK")
            return 0
        finally:
            try:
                post(base + "/stop", {})
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            rpc.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
