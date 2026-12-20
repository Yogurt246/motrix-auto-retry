#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Motrix 失败任务自动重试服务

Motrix 的插件沙箱不能调用宿主重试命令，也读不到历史失败任务的 URI。
本服务直接读取 Motrix 的 SQLite 数据库，并通过 aria2 JSON-RPC 重新添加任务：

  * 读取 %APPDATA%\\Motrix\\motrix.db 中 agg_status='error' 的任务
  * 对每个任务调用 aria2.removeDownloadResult(gid)（结果不存在时忽略）
  * 再用原 gid 调用 aria2.addUri([uri], options)
  * Motrix 主进程会自动收养（adopt）这个 gid，任务继续显示在 Motrix 中

默认一次只重试一个任务，任务之间等待 90 秒，失败按指数退避，避免 429 雪崩。

只依赖 Python 3 标准库，支持 Windows / macOS / Linux（主要针对 Windows）。
"""

from __future__ import annotations

import argparse
import heapq
import json
import logging
import logging.handlers
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

APP_NAME = "motrix-auto-retry"
VERSION = "1.0.0"
BASE_DIR = Path(__file__).resolve().parent
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 16801
DEFAULT_INTERVAL = 90.0
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_BASE_DELAY = 300.0
DEFAULT_MAX_DELAY = 3600.0
DEFAULT_SCAN_INTERVAL = 120.0
DEFAULT_MAX_PER_SCAN = 5
DEFAULT_MIN_GAP = 40.0
DEFAULT_RPC_TIMEOUT = 20.0

GID_RE = re.compile(r"^[0-9a-fA-F]{16}$")
HTTP_RE = re.compile(r"^https?://", re.I)

DEFAULT_CONFIG: Dict[str, Any] = {
    "host": DEFAULT_HOST,
    "port": DEFAULT_PORT,
    "interval": DEFAULT_INTERVAL,
    "maxAttempts": DEFAULT_MAX_ATTEMPTS,
    "baseDelay": DEFAULT_BASE_DELAY,
    "maxDelay": DEFAULT_MAX_DELAY,
    "scanInterval": DEFAULT_SCAN_INTERVAL,
    "maxPerScan": DEFAULT_MAX_PER_SCAN,
    "minGap": DEFAULT_MIN_GAP,
    "rpcTimeout": DEFAULT_RPC_TIMEOUT,
    "aria2MaxTries": 1,
    "stateFile": str(BASE_DIR / "data" / "state.json"),
    "logFile": str(BASE_DIR / "logs" / "retry-service.log"),
    "apiToken": "",
    "ensureDir": True,
    # Motrix 的 aria2 进程可能带全局 --all-proxy；很多图站会对代理 IP 返回 429。
    # 默认让重试直连，必要时再在 config.json 里把 useProxy 改成 true。
    "useProxy": False,
    "verifyDelay": 3,
}

LOG = logging.getLogger(APP_NAME)


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def now_ts() -> float:
    return time.time()


def fmt_ts(ts: Any) -> str:
    try:
        value = float(ts)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))


def deep_get(obj: Any, dotted: str, default: Any = None) -> Any:
    """同时支持 {"engine.rpcPort": 1} 和 {"engine": {"rpcPort": 1}}。"""
    if not isinstance(obj, dict):
        return default
    if dotted in obj:
        return obj[dotted]
    cur: Any = obj
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return default
    return cur


def read_json(path: Path, default: Any) -> Any:
    try:
        with path.open("r", encoding="utf-8-sig") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except Exception as exc:  # noqa: BLE001
        LOG.warning("读取 JSON 失败 %s: %s", path, exc)
        return default


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load_config(path: Optional[Path]) -> Dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if path:
        data = read_json(path, {})
        if isinstance(data, dict):
            cfg.update(data)
    return cfg


def resolve_config_paths(cfg: Dict[str, Any], config_path: Path) -> None:
    """配置里的相对路径按配置文件所在目录解析，避免依赖启动时的 CWD。"""
    base = config_path.resolve().parent
    for key in ("stateFile", "logFile"):
        raw = str(cfg.get(key) or "").strip()
        if not raw:
            continue
        path = Path(raw).expanduser()
        if not path.is_absolute():
            cfg[key] = str((base / path).resolve())


def setup_logging(level: str, log_file: Optional[Path], console: bool = True) -> None:
    LOG.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    LOG.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")

    if console:
        stream = logging.StreamHandler(sys.stdout)
        stream.setFormatter(fmt)
        try:
            sys.stdout.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
        LOG.addHandler(stream)

    if log_file:
        try:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            fh = logging.handlers.RotatingFileHandler(
                str(log_file), maxBytes=1_000_000, backupCount=3, encoding="utf-8"
            )
            fh.setFormatter(fmt)
            LOG.addHandler(fh)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("无法打开日志文件 %s: %s", log_file, exc)


# ---------------------------------------------------------------------------
# Motrix 环境
# ---------------------------------------------------------------------------

@dataclass
class MotrixEnv:
    data_dir: Path
    db_path: Path
    settings_path: Path
    settings: Dict[str, Any]
    rpc_port: int
    rpc_secret: str
    proxy: str
    no_proxy: str
    user_agent: str
    split: int
    max_conn: int
    file_allocation: str
    default_save_dir: str


def default_motrix_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "Motrix"
    return Path.home() / "AppData" / "Roaming" / "Motrix"


def build_proxy(settings: Dict[str, Any]) -> Tuple[str, str]:
    if not bool(deep_get(settings, "proxy.enabled", False)):
        return "", ""
    scopes = deep_get(settings, "proxy.scopes", {}) or {}
    if isinstance(scopes, dict) and scopes.get("download") is False:
        return "", ""
    scheme = str(deep_get(settings, "proxy.protocol", "http") or "http").lower()
    if scheme not in ("http", "https", "socks5", "socks5h", "socks4"):
        scheme = "http"
    host = str(deep_get(settings, "proxy.host", "127.0.0.1") or "127.0.0.1")
    port = int(deep_get(settings, "proxy.port", 0) or 0)
    if port <= 0:
        return "", ""
    user = str(deep_get(settings, "proxy.user", "") or "")
    password = str(deep_get(settings, "proxy.password", "") or "")
    auth = ""
    if user:
        from urllib.parse import quote

        auth = quote(user, safe="")
        if password:
            auth += ":" + quote(password, safe="")
        auth += "@"
    proxy = f"{scheme}://{auth}{host}:{port}"
    bypass = deep_get(settings, "proxy.bypass", []) or []
    no_proxy = ""
    if isinstance(bypass, list):
        no_proxy = ",".join(str(x) for x in bypass if str(x).strip())
    elif isinstance(bypass, str):
        no_proxy = bypass
    return proxy, no_proxy


def detect_env(data_dir: Optional[str] = None) -> MotrixEnv:
    directory = Path(data_dir).expanduser().resolve() if data_dir else default_motrix_dir()
    settings_path = directory / "settings.json"
    settings = read_json(settings_path, {})
    if not isinstance(settings, dict):
        settings = {}
    try:
        rpc_port = int(deep_get(settings, "engine.rpcPort", 16800) or 16800)
    except (TypeError, ValueError):
        rpc_port = 16800
    rpc_secret = str(deep_get(settings, "engine.rpcSecret", "") or "")
    proxy, no_proxy = build_proxy(settings)
    try:
        split = int(deep_get(settings, "engine.split", 1) or 1)
    except (TypeError, ValueError):
        split = 1
    try:
        max_conn = int(deep_get(settings, "engine.maxConnectionPerServer", 1) or 1)
    except (TypeError, ValueError):
        max_conn = 1
    return MotrixEnv(
        data_dir=directory,
        db_path=directory / "motrix.db",
        settings_path=settings_path,
        settings=settings,
        rpc_port=rpc_port,
        rpc_secret=rpc_secret,
        proxy=proxy,
        no_proxy=no_proxy,
        user_agent=str(deep_get(settings, "engine.userAgent", "Motrix/2.0") or "Motrix/2.0"),
        split=max(1, split),
        max_conn=max(1, max_conn),
        file_allocation=str(deep_get(settings, "engine.fileAllocation", "none") or "none"),
        default_save_dir=str(deep_get(settings, "app.defaultSaveDir", "") or ""),
    )


# ---------------------------------------------------------------------------
# 任务读取
# ---------------------------------------------------------------------------

@dataclass
class Task:
    motrix_id: str
    name: str
    gid: str
    uris: List[str]
    save_dir: str
    filename: str
    final_path: str
    disk_path: str
    error_code: str
    error_message: str

    @property
    def target_path(self) -> Path:
        if self.final_path:
            return Path(self.final_path)
        return Path(self.save_dir) / self.filename

    def is_downloaded(self) -> bool:
        try:
            return self.target_path.is_file() and self.target_path.stat().st_size > 0
        except OSError:
            return False


def parse_uris(raw: Any) -> List[str]:
    data: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            data = json.loads(text)
        except Exception:
            data = [text]
    if not isinstance(data, list):
        data = [data]
    result: List[str] = []
    seen = set()
    for item in data:
        value = ""
        if isinstance(item, str):
            value = item
        elif isinstance(item, dict):
            value = str(item.get("uri") or item.get("url") or "")
        value = value.strip()
        if value and HTTP_RE.match(value) and value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    uri = "file:" + db_path.as_posix() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=8.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only = ON")
    con.execute("PRAGMA busy_timeout = 8000")
    return con


TASK_SELECT = """
SELECT
    t.motrix_id,
    t.name,
    t.agg_status,
    t.error_code,
    t.error_message,
    t.final_path,
    t.final_name,
    t.save_dir,
    i.gid,
    i.uris,
    i.disk_path
FROM tasks t
JOIN task_instances i ON i.motrix_id = t.motrix_id
WHERE i.rowid = (
    SELECT MAX(i2.rowid) FROM task_instances i2 WHERE i2.motrix_id = t.motrix_id
)
"""


def _row_to_task(row: sqlite3.Row, default_save_dir: str = "") -> Task:
    save_dir = str(row["save_dir"] or default_save_dir or "")
    name = str(row["name"] or "")
    filename = str(row["final_name"] or name or "")
    filename = filename.replace("\\", "/").split("/")[-1]
    if filename in ("", ".", ".."):
        filename = name.replace("\\", "/").split("/")[-1] or "download"
    final_path = str(row["final_path"] or "")
    if not final_path and save_dir:
        final_path = str(Path(save_dir) / filename)
    return Task(
        motrix_id=str(row["motrix_id"]),
        name=name,
        gid=str(row["gid"] or ""),
        uris=parse_uris(row["uris"]),
        save_dir=save_dir,
        filename=filename,
        final_path=final_path,
        disk_path=str(row["disk_path"] or ""),
        error_code=str(row["error_code"] or ""),
        error_message=str(row["error_message"] or ""),
    )


def read_error_tasks(env: MotrixEnv) -> List[Task]:
    if not env.db_path.exists():
        LOG.error("Motrix 数据库不存在: %s", env.db_path)
        return []
    for attempt in range(1, 4):
        try:
            con = _connect_ro(env.db_path)
            try:
                rows = con.execute(
                    TASK_SELECT + " AND t.agg_status = 'error' ORDER BY t.updated_at ASC"
                ).fetchall()
            finally:
                con.close()
            tasks = [_row_to_task(r, env.default_save_dir) for r in rows]
            return [t for t in tasks if t.uris]
        except sqlite3.OperationalError as exc:
            if attempt >= 3:
                LOG.error("读取数据库失败: %s", exc)
                return []
            time.sleep(0.8)
    return []


def read_task_by_id(env: MotrixEnv, motrix_id: str) -> Optional[Task]:
    if not env.db_path.exists():
        return None
    try:
        con = _connect_ro(env.db_path)
        try:
            row = con.execute(
                TASK_SELECT + " AND t.motrix_id = ? LIMIT 1", (motrix_id,)
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error as exc:
        LOG.warning("按 id 读取任务失败 %s: %s", motrix_id, exc)
        return None
    return _row_to_task(row, env.default_save_dir) if row else None


# ---------------------------------------------------------------------------
# aria2 JSON-RPC
# ---------------------------------------------------------------------------

class RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class Aria2Rpc:
    def __init__(self, port: int, secret: str, timeout: float = DEFAULT_RPC_TIMEOUT):
        self.url = f"http://127.0.0.1:{port}/jsonrpc"
        self.secret = secret
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _post(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.url,
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
                err = obj.get("error") or {}
                raise RpcError(int(err.get("code", exc.code)), str(err.get("message", raw[:300])))
            except RpcError:
                raise
            except Exception:
                raise RpcError(exc.code, raw.decode("utf-8", "replace")[:300])
        except urllib.error.URLError as exc:
            raise RpcError(-1, f"无法连接 aria2 RPC: {exc.reason}")
        try:
            obj = json.loads(raw.decode("utf-8", "replace"))
        except Exception as exc:
            raise RpcError(-1, f"aria2 返回非 JSON: {exc}")
        if not isinstance(obj, dict):
            raise RpcError(-1, "aria2 返回格式错误")
        if "error" in obj:
            err = obj.get("error") or {}
            raise RpcError(int(err.get("code", -1)), str(err.get("message", "unknown")))
        return obj

    def call(self, method: str, params: Optional[List[Any]] = None) -> Any:
        payload = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": method,
            "params": [f"token:{self.secret}"] + list(params or []),
        }
        obj = self._post(payload)
        return obj.get("result")

    def get_version(self) -> str:
        return str(self.call("aria2.getVersion").get("version", ""))

    def remove_result(self, gid: str) -> bool:
        if not gid:
            return False
        try:
            self.call("aria2.removeDownloadResult", [gid])
            return True
        except RpcError as exc:
            text = (exc.message or "").lower()
            if "not found" in text or "is not found" in text:
                return False
            raise

    def add_uri(self, uris: List[str], options: Dict[str, str]) -> str:
        result = self.call("aria2.addUri", [uris, options])
        return str(result or "")

    def tell_status(self, gid: str) -> Dict[str, Any]:
        result = self.call("aria2.tellStatus", [gid])
        return result if isinstance(result, dict) else {}


def build_options(task: Task, env: MotrixEnv, cfg: Dict[str, Any]) -> Dict[str, str]:
    save_dir = task.save_dir or env.default_save_dir
    if not save_dir:
        raise ValueError("任务没有保存目录")
    directory = Path(save_dir).expanduser()
    if bool(cfg.get("ensureDir", True)):
        directory.mkdir(parents=True, exist_ok=True)
    filename = task.filename.replace("\\", "/").split("/")[-1]
    if filename in ("", ".", ".."):
        raise ValueError("任务没有合法文件名")
    options: Dict[str, str] = {
        "dir": str(directory),
        "out": filename,
        "continue": "true",
        "max-tries": str(max(1, int(cfg.get("aria2MaxTries", 1)))),
        "retry-wait": "0",
        "split": str(max(1, env.split)),
        "max-connection-per-server": str(max(1, env.max_conn)),
        "auto-file-renaming": "false",
        "file-allocation": env.file_allocation or "none",
    }
    if env.user_agent:
        options["user-agent"] = env.user_agent
    if bool(cfg.get("useProxy", False)):
        if env.proxy:
            options["all-proxy"] = env.proxy
            if env.no_proxy:
                options["no-proxy"] = env.no_proxy
    else:
        # aria2 启动参数里有全局 --all-proxy，必须显式置空才能直连。
        options["all-proxy"] = ""
        options["no-proxy"] = "*"
    if GID_RE.match(task.gid or ""):
        options["gid"] = task.gid.lower()
    return options


# ---------------------------------------------------------------------------
# 状态存储
# ---------------------------------------------------------------------------

class StateStore:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        self.data: Dict[str, Any] = {"version": 1, "updated_at": now_ts(), "tasks": {}}
        self.load()

    def load(self) -> None:
        data = read_json(self.path, None)
        if isinstance(data, dict) and isinstance(data.get("tasks"), dict):
            self.data = data
        else:
            self.data = {"version": 1, "updated_at": now_ts(), "tasks": {}}

    def save(self) -> None:
        self.data["updated_at"] = now_ts()
        write_json_atomic(self.path, self.data)

    def get(self, task_id: str) -> Dict[str, Any]:
        with self.lock:
            value = self.data["tasks"].get(task_id)
            return dict(value) if isinstance(value, dict) else {}

    def ensure(self, task_id: str) -> Dict[str, Any]:
        with self.lock:
            value = self.data["tasks"].setdefault(task_id, {})
            return value

    def remove(self, task_id: str) -> None:
        with self.lock:
            if task_id in self.data["tasks"]:
                self.data["tasks"].pop(task_id, None)
                self.save()

    def mark_attempt(self, task: Task, ok: bool, error: str, gid: str = "", cfg: Optional[Dict[str, Any]] = None) -> None:
        cfg = cfg or {}
        with self.lock:
            st = self.data["tasks"].setdefault(task.motrix_id, {})
            attempts = int(st.get("attempts", 0)) + 1
            ts = now_ts()
            base = float(cfg.get("baseDelay", DEFAULT_BASE_DELAY))
            cap = float(cfg.get("maxDelay", DEFAULT_MAX_DELAY))
            interval = float(cfg.get("interval", DEFAULT_INTERVAL))
            delay = min(cap, base * (2 ** max(0, attempts - 1)))
            st.update(
                {
                    "attempts": attempts,
                    "last_ts": ts,
                    "last_ok": ts if ok else float(st.get("last_ok", 0) or 0),
                    "last_error": error,
                    "last_gid": gid or task.gid,
                    "next_ts": ts + (interval if ok else delay),
                    "name": task.name,
                }
            )
            self.save()

    def mark_done(self, task_id: str) -> None:
        self.remove(task_id)

    def summary(self) -> Dict[str, Any]:
        with self.lock:
            tasks = list(self.data["tasks"].values())
        return {
            "tracked": len(tasks),
            "attempts": sum(int(t.get("attempts", 0) or 0) for t in tasks),
            "exhausted": sum(
                1
                for t in tasks
                if int(t.get("attempts", 0) or 0) >= int(DEFAULT_CONFIG["maxAttempts"])
            ),
        }


# ---------------------------------------------------------------------------
# 服务主体
# ---------------------------------------------------------------------------

class RetryService:
    def __init__(self, env: MotrixEnv, cfg: Dict[str, Any], dry_run: bool = False):
        self.env = env
        self.cfg = cfg
        self.dry_run = dry_run
        self.state = StateStore(Path(str(cfg.get("stateFile"))))
        self.rpc = Aria2Rpc(
            env.rpc_port, env.rpc_secret, float(cfg.get("rpcTimeout", DEFAULT_RPC_TIMEOUT))
        )
        self.max_attempts = int(cfg.get("maxAttempts", DEFAULT_MAX_ATTEMPTS))
        self.interval = float(cfg.get("interval", DEFAULT_INTERVAL))
        self.base_delay = float(cfg.get("baseDelay", DEFAULT_BASE_DELAY))
        self.max_delay = float(cfg.get("maxDelay", DEFAULT_MAX_DELAY))
        self.scan_interval = float(cfg.get("scanInterval", DEFAULT_SCAN_INTERVAL))
        self.max_per_scan = int(cfg.get("maxPerScan", DEFAULT_MAX_PER_SCAN))
        self.min_gap = float(cfg.get("minGap", DEFAULT_MIN_GAP))

        self._heap: List[Tuple[float, int, Task]] = []
        self._seq = 0
        self._queued: set[str] = set()
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._scanner: Optional[threading.Thread] = None
        self._next_dispatch = 0.0
        self._last_scan = 0.0
        self._last_scan_count = 0
        self._last_error = ""
        self._started_at = now_ts()
        self._dispatch_count = 0

    # ---- 队列 ---------------------------------------------------------
    def enqueue(self, task: Task, force: bool = False) -> bool:
        if not task.uris:
            return False
        st = self.state.get(task.motrix_id)
        if st.get("done"):
            return False
        attempts = int(st.get("attempts", 0) or 0)
        if attempts >= self.max_attempts and not force:
            return False
        with self._cond:
            if task.motrix_id in self._queued:
                return False
            ts = now_ts()
            due = ts if force else max(ts, float(st.get("next_ts", 0) or 0))
            last = float(st.get("last_ts", 0) or 0)
            if last and due < last + self.min_gap:
                due = last + self.min_gap
            self._seq += 1
            heapq.heappush(self._heap, (due, self._seq, task))
            self._queued.add(task.motrix_id)
            self._cond.notify_all()
        return True

    def _pop_due(self, wait: bool = True) -> Optional[Task]:
        with self._cond:
            while not self._stop.is_set():
                if not self._heap:
                    if not wait:
                        return None
                    self._cond.wait(timeout=1.0)
                    continue
                due, _, task = self._heap[0]
                ts = now_ts()
                if self._next_dispatch > ts:
                    due = max(due, self._next_dispatch)
                if due > ts:
                    if not wait:
                        return None
                    self._cond.wait(timeout=min(5.0, max(0.2, due - ts)))
                    continue
                heapq.heappop(self._heap)
                self._queued.discard(task.motrix_id)
                return task
        return None

    # ---- 扫描 ---------------------------------------------------------
    def reconcile(self, reason: str = "manual", limit: Optional[int] = None) -> Dict[str, Any]:
        tasks = read_error_tasks(self.env)
        active_ids = {t.motrix_id for t in tasks}
        with self.state.lock:
            for task_id in list(self.state.data["tasks"].keys()):
                if task_id not in active_ids:
                    self.state.data["tasks"].pop(task_id, None)
            self.state.save()

        queued = 0
        skipped_done = 0
        skipped_exhausted = 0
        cap = int(limit if limit is not None else self.max_per_scan)
        for task in tasks:
            if task.is_downloaded():
                self.state.mark_done(task.motrix_id)
                skipped_done += 1
                continue
            st = self.state.get(task.motrix_id)
            if int(st.get("attempts", 0) or 0) >= self.max_attempts:
                skipped_exhausted += 1
                continue
            if self.enqueue(task):
                queued += 1
            if queued >= cap:
                break

        self._last_scan = now_ts()
        self._last_scan_count = len(tasks)
        result = {
            "ok": True,
            "reason": reason,
            "scanned": len(tasks),
            "queued": queued,
            "downloaded": skipped_done,
            "exhausted": skipped_exhausted,
            "candidates": len(tasks),
            "queue": self.queue_size(),
        }
        LOG.info(
            "扫描(%s): 失败任务 %d，本次入队 %d，已完成 %d，达上限 %d",
            reason,
            len(tasks),
            queued,
            skipped_done,
            skipped_exhausted,
        )
        return result

    # ---- 执行 ---------------------------------------------------------
    def _confirm_retry(self, task: Task, gid: str) -> Tuple[bool, str]:
        """提交后短暂观察，避免把“已入队但立刻 429”误记为成功。"""
        delay = float(self.cfg.get("verifyDelay", 3) or 0)
        if delay > 0:
            time.sleep(delay)
        if task.is_downloaded():
            return True, ""
        try:
            status = self.rpc.tell_status(gid)
        except RpcError as exc:
            if task.is_downloaded():
                return True, ""
            return False, exc.message or "gid 已不存在"
        state_name = str(status.get("status") or "")
        if state_name in ("error", "removed"):
            return False, str(status.get("errorMessage") or state_name)
        if state_name in ("active", "waiting", "paused", "complete"):
            return True, ""
        return False, f"unexpected status: {state_name or 'empty'}"

    def process_task(self, task: Task) -> bool:
        fresh = read_task_by_id(self.env, task.motrix_id)
        if fresh is None:
            self.state.mark_done(task.motrix_id)
            LOG.info("任务已不存在，移除状态: %s", task.motrix_id)
            return False
        if fresh.is_downloaded():
            self.state.mark_done(fresh.motrix_id)
            LOG.info("文件已存在，跳过: %s", fresh.target_path)
            return False
        st = self.state.get(fresh.motrix_id)
        if int(st.get("attempts", 0) or 0) >= self.max_attempts:
            LOG.warning("任务达到最大尝试次数，跳过: %s (%s)", fresh.name, fresh.motrix_id)
            return False
        if not fresh.uris:
            LOG.warning("任务没有可用 URI，跳过: %s", fresh.motrix_id)
            return False

        try:
            options = build_options(fresh, self.env, self.cfg)
        except Exception as exc:  # noqa: BLE001
            self.state.mark_attempt(fresh, False, f"构建参数失败: {exc}", cfg=self.cfg)
            self._last_error = str(exc)
            LOG.error("构建参数失败 %s: %s", fresh.name, exc)
            return False

        if self.dry_run:
            LOG.info(
                "[dry-run] 将重试 %s gid=%s uri=%s dir=%s out=%s",
                fresh.name,
                fresh.gid,
                fresh.uris[0][:120],
                options.get("dir"),
                options.get("out"),
            )
            # dry-run 不写状态，避免影响真实运行的退避计数
            return True

        LOG.info(
            "重试 %s (gid=%s, 尝试 %d/%d)",
            fresh.name,
            fresh.gid or "new",
            int(st.get("attempts", 0) or 0) + 1,
            self.max_attempts,
        )
        try:
            if fresh.gid:
                try:
                    removed = self.rpc.remove_result(fresh.gid)
                    LOG.debug("removeDownloadResult %s -> %s", fresh.gid, removed)
                except RpcError as exc:
                    # 活动中的任务不能删除结果；不要强行打断
                    LOG.warning("无法移除旧结果 %s: %s", fresh.gid, exc.message)
                    self.state.mark_attempt(fresh, False, f"remove: {exc.message}", cfg=self.cfg)
                    return False
            new_gid = self.rpc.add_uri(fresh.uris, options)
            if not new_gid:
                raise RpcError(-1, "addUri 未返回 gid")
            LOG.info("已提交 aria2: %s -> gid=%s", fresh.name, new_gid)
            ok, verify_error = self._confirm_retry(fresh, new_gid)
            self.state.mark_attempt(fresh, ok, verify_error, gid=new_gid, cfg=self.cfg)
            self._dispatch_count += 1
            self._next_dispatch = now_ts() + self.interval
            if not ok:
                self._last_error = verify_error
                LOG.warning("提交后仍未成功 %s: %s", fresh.name, verify_error)
            return ok
        except RpcError as exc:
            self._last_error = exc.message
            self.state.mark_attempt(fresh, False, exc.message, cfg=self.cfg)
            LOG.error("重试失败 %s: [%s] %s", fresh.name, exc.code, exc.message)
            return False
        except Exception as exc:  # noqa: BLE001
            self._last_error = str(exc)
            self.state.mark_attempt(fresh, False, str(exc), cfg=self.cfg)
            LOG.exception("重试异常 %s", fresh.name)
            return False

    def retry_now(self, task_id: str) -> Dict[str, Any]:
        task = read_task_by_id(self.env, task_id)
        if task is None:
            return {"ok": False, "error": "task_not_found"}
        if task.is_downloaded():
            return {"ok": False, "error": "already_downloaded"}
        if not task.uris:
            return {"ok": False, "error": "no_uri"}
        st = self.state.get(task_id)
        if int(st.get("attempts", 0) or 0) >= self.max_attempts:
            return {"ok": False, "error": "max_attempts_reached", "attempts": st.get("attempts")}
        ok = self.enqueue(task, force=True)
        return {"ok": True, "queued": ok, "taskId": task_id, "name": task.name}

    # ---- 线程 ---------------------------------------------------------
    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            task = self._pop_due(wait=True)
            if task is None:
                continue
            try:
                self.process_task(task)
            except Exception:  # noqa: BLE001
                LOG.exception("工作线程异常")

    def _scanner_loop(self) -> None:
        # 启动时先等 3 秒，避免和 Motrix 启动/插件初始化抢资源
        if self._stop.wait(3.0):
            return
        while not self._stop.is_set():
            try:
                self.reconcile("periodic")
            except Exception:  # noqa: BLE001
                LOG.exception("周期扫描异常")
            if self._stop.wait(max(10.0, self.scan_interval)):
                return

    def start(self) -> None:
        if not self.cfg.get("_no_scan"):
            self.reconcile("startup")
        self._worker = threading.Thread(target=self._worker_loop, name="retry-worker", daemon=True)
        self._worker.start()
        self._scanner = threading.Thread(target=self._scanner_loop, name="retry-scanner", daemon=True)
        self._scanner.start()

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        for thread in (self._worker, self._scanner):
            if thread and thread.is_alive():
                thread.join(timeout=2.0)

    def drain(self, limit: Optional[int] = None) -> int:
        count = 0
        cap = int(limit if limit is not None else 10_000)
        while count < cap:
            task = self._pop_due(wait=False)
            if task is None:
                break
            self.process_task(task)
            count += 1
        return count

    def queue_size(self) -> int:
        with self._cond:
            return len(self._heap)

    def status(self) -> Dict[str, Any]:
        with self.state.lock:
            tracked = len(self.state.data["tasks"])
            attempts = sum(int(v.get("attempts", 0) or 0) for v in self.state.data["tasks"].values())
            next_values = [float(v.get("next_ts", 0) or 0) for v in self.state.data["tasks"].values()]
        with self._cond:
            queue = len(self._heap)
            next_due = min((item[0] for item in self._heap), default=0.0)
        return {
            "ok": True,
            "version": VERSION,
            "dryRun": self.dry_run,
            "queue": queue,
            "tracked": tracked,
            "attempts": attempts,
            "maxAttempts": self.max_attempts,
            "interval": self.interval,
            "lastScan": self._last_scan,
            "lastScanText": fmt_ts(self._last_scan),
            "lastScanCount": self._last_scan_count,
            "lastError": self._last_error,
            "nextDue": next_due,
            "nextDueText": fmt_ts(next_due),
            "nextTracked": fmt_ts(min(next_values) if next_values else 0),
            "dispatched": self._dispatch_count,
            "uptime": now_ts() - self._started_at,
            "db": str(self.env.db_path),
            "rpcPort": self.env.rpc_port,
        }

    def health(self) -> Dict[str, Any]:
        db_ok = self.env.db_path.exists()
        rpc_version = ""
        rpc_error = ""
        try:
            rpc_version = self.rpc.get_version()
        except Exception as exc:  # noqa: BLE001
            rpc_error = str(exc)
        return {
            "ok": db_ok and not rpc_error,
            "version": VERSION,
            "db": str(self.env.db_path),
            "dbExists": db_ok,
            "rpcPort": self.env.rpc_port,
            "rpcVersion": rpc_version,
            "rpcError": rpc_error,
            "proxy": self.env.proxy,
            "pid": os.getpid(),
        }


# ---------------------------------------------------------------------------
# HTTP API
# ---------------------------------------------------------------------------

class ApiHandler:
    """mixin：由 make_handler 动态绑定 service。"""


def make_handler(service: RetryService):
    class Handler(ApiHandler, BaseHTTPRequestHandler):
        server_version = f"MotrixAutoRetry/{VERSION}"

        def _send(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _read_json(self) -> Dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                length = 0
            if length <= 0:
                return {}
            if length > 64 * 1024:
                raise ValueError("body too large")
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8", "replace"))
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}

        def _allowed(self) -> bool:
            token = str(service.cfg.get("apiToken", "") or "")
            if not token:
                return True
            return self.headers.get("X-Retry-Token", "") == token

        def do_GET(self) -> None:  # noqa: N802
            if not self._allowed():
                self._send(401, {"ok": False, "error": "unauthorized"})
                return
            path = self.path.split("?", 1)[0]
            if path == "/health":
                self._send(200, service.health())
            elif path == "/status":
                self._send(200, service.status())
            elif path == "/scan":
                self._send(405, {"ok": False, "error": "use POST"})
            else:
                self._send(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._allowed():
                self._send(401, {"ok": False, "error": "unauthorized"})
                return
            path = self.path.split("?", 1)[0]
            try:
                body = self._read_json()
            except ValueError as exc:
                self._send(413, {"ok": False, "error": str(exc)})
                return
            if path == "/scan":
                result = service.reconcile(str(body.get("source") or "api"))
                self._send(200, result)
            elif path == "/retry":
                task_id = str(body.get("taskId") or "").strip()
                if not task_id:
                    self._send(400, {"ok": False, "error": "taskId required"})
                    return
                result = service.retry_now(task_id)
                self._send(200 if result.get("ok") else 409, result)
            elif path == "/stop":
                self._send(200, {"ok": True, "message": "stopping"})
                threading.Thread(target=service.stop, daemon=True).start()
                threading.Thread(
                    target=lambda: self.server.shutdown() if hasattr(self.server, "shutdown") else None,
                    daemon=True,
                ).start()
            else:
                self._send(404, {"ok": False, "error": "not found"})

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            LOG.debug("HTTP %s - %s", self.address_string(), fmt % args)

    return Handler


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Motrix 失败任务自动重试服务",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--config", help="JSON 配置文件路径")
    parser.add_argument("--data-dir", help="Motrix 数据目录（默认 %%APPDATA%%\\Motrix）")
    parser.add_argument("--host", help=f"监听地址（默认 {DEFAULT_HOST}）")
    parser.add_argument("--port", type=int, help=f"监听端口（默认 {DEFAULT_PORT}）")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不调用 aria2")
    parser.add_argument("--once", action="store_true", help="扫描并处理本轮到期任务后退出")
    parser.add_argument("--task", help="只重试指定 motrix_id 后退出")
    parser.add_argument("--limit", type=int, help="--once 最多处理多少个任务")
    parser.add_argument("--interval", type=float, help="任务之间的最小间隔秒数")
    parser.add_argument("--max-attempts", type=int, help="每个任务最大尝试次数")
    parser.add_argument("--base-delay", type=float, help="首次失败退避秒数")
    parser.add_argument("--scan-interval", type=float, help="周期扫描间隔秒数")
    parser.add_argument("--log-level", default="INFO", help="DEBUG/INFO/WARNING/ERROR")
    parser.add_argument("--no-scan", action="store_true", help="启动时不立即扫描")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    config_path = Path(args.config).expanduser().resolve() if args.config else None
    cfg = load_config(config_path)
    if config_path:
        resolve_config_paths(cfg, config_path)
    if args.host:
        cfg["host"] = args.host
    if args.port:
        cfg["port"] = int(args.port)
    if args.interval is not None:
        cfg["interval"] = float(args.interval)
    if args.max_attempts is not None:
        cfg["maxAttempts"] = int(args.max_attempts)
    if args.base_delay is not None:
        cfg["baseDelay"] = float(args.base_delay)
    if args.scan_interval is not None:
        cfg["scanInterval"] = float(args.scan_interval)

    setup_logging(args.log_level, Path(str(cfg.get("logFile"))) if cfg.get("logFile") else None)
    env = detect_env(args.data_dir)
    LOG.info("Motrix 数据目录: %s", env.data_dir)
    LOG.info("数据库: %s", env.db_path)
    LOG.info("aria2 RPC: 127.0.0.1:%s", env.rpc_port)
    if bool(cfg.get("useProxy", False)) and env.proxy:
        LOG.info("下载代理: %s", env.proxy)
    else:
        LOG.info("下载代理: 禁用（直连，避免图站对代理 IP 返回 429）")

    service = RetryService(env, cfg, dry_run=args.dry_run)

    if args.task:
        result = service.retry_now(args.task)
        if result.get("ok"):
            # 最多处理这一个任务；dry-run 也走一遍以便打印计划
            service.drain(limit=1)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1

    if args.once:
        if not args.no_scan:
            service.reconcile("once")
        count = service.drain(limit=args.limit)
        print(
            json.dumps(
                {
                    "ok": True,
                    "processed": count,
                    "status": service.status(),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    service.start()
    host = str(cfg.get("host", DEFAULT_HOST))
    port = int(cfg.get("port", DEFAULT_PORT))

    httpd = ThreadingHTTPServer((host, port), make_handler(service))
    httpd.daemon_threads = True
    httpd.allow_reuse_address = True
    LOG.info("重试服务已启动: http://%s:%s", host, port)
    LOG.info("健康检查: curl http://%s:%s/health", host, port)
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        LOG.info("收到 Ctrl+C，正在退出")
    finally:
        service.stop()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
