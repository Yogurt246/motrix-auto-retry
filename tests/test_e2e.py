#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""不接触真实 Motrix 的端到端测试：临时 SQLite + mock aria2 JSON-RPC。"""

from __future__ import annotations

import json
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
PY = sys.executable

# 中文 Windows 默认控制台/管道可能是 GBK；测试输出统一用 UTF-8，避免 UnicodeEncodeError。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


class MockRpc(BaseHTTPRequestHandler):
    calls = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        method = payload.get("method") or ""
        params = payload.get("params") or []
        token = params[0] if params else ""
        args = params[1:] if len(params) > 1 else []
        MockRpc.calls.append({"token": token, "method": method, "args": args})
        result = "OK"
        if method == "aria2.getVersion":
            result = {"version": "1.37.0", "enabledFeatures": []}
        elif method == "aria2.addUri":
            result = args[1].get("gid", "0123456789abcdef")
        elif method == "aria2.tellStatus":
            result = {
                "status": "active",
                "totalLength": "100",
                "completedLength": "0",
                "files": [{"path": str(Path(tempfile.gettempdir()) / "motrix-retry-test-file.bin")}],
            }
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


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="motrix-retry-test-") as tmp:
        root = Path(tmp)
        data = root / "motrix"
        data.mkdir()
        rpc_port = free_port()
        save_dir = root / "downloads"
        save_dir.mkdir()
        settings = {
            "engine.rpcPort": rpc_port,
            "engine.rpcSecret": "testsecret",
            "engine.split": 1,
            "engine.maxConnectionPerServer": 1,
            "engine.userAgent": "Motrix/2.0",
            "app.defaultSaveDir": str(save_dir),
            "proxy.enabled": False,
        }
        (data / "settings.json").write_text(json.dumps(settings), encoding="utf-8")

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
            (
                "test-task-1",
                "file.bin",
                "error",
                "DL_SERVER_ERROR",
                "status=429",
                "",
                "file.bin",
                str(save_dir),
                "2026-01-01T00:00:00Z",
            ),
        )
        con.execute(
            "INSERT INTO task_instances VALUES (?,?,?,?,?)",
            (
                "test-inst-1",
                "test-task-1",
                "0123456789abcdef",
                json.dumps(["https://example.com/file.bin"]),
                str(save_dir / "file.bin.motrix"),
            ),
        )
        con.commit()
        con.close()

        server = ThreadingHTTPServer(("127.0.0.1", rpc_port), MockRpc)
        threading.Thread(target=server.serve_forever, daemon=True).start()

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
        cmd = [
            PY,
            str(PROJECT / "retry_service.py"),
            "--config",
            str(config),
            "--data-dir",
            str(data),
            "--once",
            "--limit",
            "1",
            "--log-level",
            "INFO",
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        server.shutdown()
        print("STDOUT:\n" + proc.stdout)
        print("STDERR:\n" + proc.stderr)
        if proc.returncode != 0:
            print("service failed")
            return 1

        methods = [c["method"] for c in MockRpc.calls]
        print("CALLS:", json.dumps(MockRpc.calls, ensure_ascii=False, indent=2))
        add = [c for c in MockRpc.calls if c["method"] == "aria2.addUri"]
        assert "aria2.removeDownloadResult" in methods, methods
        assert len(add) == 1, add
        assert add[0]["token"] == "token:testsecret", add
        gid = add[0]["args"][1].get("gid")
        assert gid == "0123456789abcdef", add
        assert add[0]["args"][1].get("dir") == str(save_dir), add
        assert add[0]["args"][1].get("out") == "file.bin", add
        assert add[0]["args"][0] == ["https://example.com/file.bin"], add
        state = json.loads((root / "state.json").read_text(encoding="utf-8"))
        print("STATE:", json.dumps(state, ensure_ascii=False, indent=2))
        assert state["tasks"]["test-task-1"]["attempts"] == 1
        print("E2E OK")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
