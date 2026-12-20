# Motrix 自动重试失败任务

给 Motrix 2.4.x 用的“失败任务自动重下”工具：监听进入 `error` 状态的下载，按可控节奏重新提交，尽量避免把 429 限流变成重试风暴。

## 为什么不是“纯插件”

Motrix 的插件沙箱（QuickJS）不能：

- 读取 `motrix.db` 里的历史失败任务；
- 拿到失败任务的原始 URI / `gid`；
- 调用宿主的 `command:retryTasks`；
- 启动外部进程。

所以工具由两部分组成：

| 部分 | 作用 |
|---|---|
| `retry_service.py` | 真正的重试器：读 SQLite、调 aria2 JSON-RPC、限速与退避 |
| `plugin/` | Motrix 插件：新任务失败时通知 helper，并提供手动命令 |

插件负责“触发”，helper 负责“干活”。

## 工作原理

1. helper 读取 `%APPDATA%\Motrix\motrix.db` 中 `tasks.agg_status='error'` 且最新 `task_instances.uris` 非空的任务。
2. 对每个任务调用 `aria2.removeDownloadResult(gid)`；结果已不存在时忽略错误。
3. 用**原 gid** 调用 `aria2.addUri([uri], {gid, dir, out, ...})`，复用原来的任务身份。
4. Motrix 主进程的轮询器发现同一个 gid 从 `error` 变成 `downloading` 时会更新原任务；如果 gid 已不在内存，则作为新任务收养。
5. 同一时间只重试一个任务，任务之间至少等待 `interval` 秒；失败按 `baseDelay` 起步的指数退避，最多 `maxAttempts` 次。

> 429 是站点限流，不是链接失效。helper 不能保证全部成功，但会把重试摊开，并支持按站点限流情况调整等待时间。

## 环境要求

- Windows（helper 本身可跨平台，本文按 Windows 写）
- Motrix 2.4.x
- Python 3.9+（只用标准库，不需要 `pip install`）

检查 Python：

```powershell
py -3 --version
# 或
python --version
```

## 安装

在项目目录执行：

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

安装脚本会：

- 复制插件到 `%APPDATA%\Motrix\plugins\local.auto-retry`
- 复制 helper 到 `%LOCALAPPDATA%\MotrixAutoRetry`
- 创建 `config.json`、`data\`、`logs\`
- **不会**自动启动服务，**不会**设置登录启动

查看将写入的路径：

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -DryRun
```

打包成可分发文件：

```powershell
python pack_plugin.py
# 生成 local.auto-retry-1.0.0.moext
```

需要登录时自动启动（谨慎：会自动重试历史失败任务）：

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Startup
```

## 启动

双击：

```text
%LOCALAPPDATA%\MotrixAutoRetry\start-retry-service.bat
```

或手动：

```powershell
python "%LOCALAPPDATA%\MotrixAutoRetry\retry_service.py" --config "%LOCALAPPDATA%\MotrixAutoRetry\config.json"
```

看到下面这行即启动成功：

```text
重试服务已启动: http://127.0.0.1:16801
```

然后**完全退出 Motrix（托盘退出）并重新打开**，在“插件”页应看到“自动重试失败任务”。

## 使用

### 自动模式

- helper 启动后立即扫描一次，之后按 `scanInterval` 周期扫描；
- 每次最多入队 `maxPerScan` 个任务，worker 一次只重试一个，任务间隔为 `interval` 秒；
- 插件在 `onError` 时把新失败通知 helper；
- 历史失败任务由 helper 自己周期扫描，不依赖插件启动事件。

### 手动命令

```powershell
# 只扫描并入队，不实际重试
python retry_service.py --dry-run --once

# 扫描并处理本轮到期任务
python retry_service.py --once

# 只重试一个任务（motrix_id 可从数据库/日志里找）
python retry_service.py --task 01a22cbc-d6e4-720e-9299-4e5aa9d82e66

# 查看服务状态
curl http://127.0.0.1:16801/status

# 手动触发扫描
curl -X POST http://127.0.0.1:16801/scan -H "Content-Type: application/json" -d "{\"source\":\"manual\"}"
```

插件命令 ID：

- `local.auto-retry.scan`：立即扫描失败任务
- `local.auto-retry.status`：查看队列/尝试次数

## 配置

编辑 `%LOCALAPPDATA%\MotrixAutoRetry\config.json`，改完重启 helper。

| 键 | 示例值 | 说明 |
|---|---:|---|
| `port` | `16801` | helper HTTP 端口；改了要同步插件配置 `helperUrl` |
| `interval` | `90` | 两个任务之间的最小秒数 |
| `maxAttempts` | `5` | 每个任务最多尝试次数 |
| `baseDelay` | `300` | 首次失败退避秒数 |
| `maxDelay` | `3600` | 最大退避秒数 |
| `scanInterval` | `120` | 周期扫描间隔 |
| `maxPerScan` | `5` | 每次扫描最多入队数 |
| `minGap` | `40` | 扫描时只考虑 `updated_at` 早于 N 秒的任务，避免和 Motrix 自己的重试抢 |
| `aria2MaxTries` | `1` | 传给 aria2 的 `max-tries`；重试由 helper 控制，避免 aria2 内部连续重试 |
| `rpcTimeout` | `20` | aria2 RPC 超时 |
| `useProxy` | `false` | **关键**：默认首试不使用代理。Motrix 的 aria2 可能带全局 `--all-proxy`，部分站点会对代理 IP 返回 429；改成 `true` 才会走 `settings.json` 里的代理 |
| `verifyDelay` | `3` | 提交后观察几秒再判定成功/失败，避免把“已入队但立刻 429”误记为成功 |
| `stateFile` | `data/state.json` | 相对配置文件目录 |
| `logFile` | `logs/retry-service.log` | 相对配置文件目录 |
| `apiToken` | 空 | 可选；设置后请求需带 `X-Retry-Token` |

## 文件

```text
motrix-auto-retry/
├─ retry_service.py          # helper
├─ config.example.json
├─ install.ps1
├─ uninstall.ps1
├─ start-retry-service.bat
├─ plugin/
│  ├─ motrix-plugin.json
│  └─ dist/plugin.js
├─ pack_plugin.py            # 打包成 .moext
└─ tests/
   ├─ test_e2e.py            # mock aria2 + 临时 SQLite
   └─ test_http.py           # HTTP API
```

安装后：

- 插件：`%APPDATA%\Motrix\plugins\local.auto-retry`
- helper：`%LOCALAPPDATA%\MotrixAutoRetry`
- 日志：`%LOCALAPPDATA%\MotrixAutoRetry\logs\retry-service.log`
- 状态：`%LOCALAPPDATA%\MotrixAutoRetry\data\state.json`

## 测试

不接触真实 Motrix 任务：

```powershell
python tests\test_e2e.py
python tests\test_http.py
```

测试使用临时 SQLite、临时下载目录和 mock aria2 JSON-RPC，不会请求真实站点。

## 常见问题

**插件页没有出现**

- 确认目录名是 `local.auto-retry`，且 `motrix-plugin.json` 的 `id` 相同；
- 社区插件不能使用 `motrix.*`、`official.*`、`verified.*`、`system.*` 这些保留发布者前缀，否则会被 Motrix 静默忽略；
- 完全退出 Motrix 再启动，不是只关窗口；
- 查看 Motrix 日志/插件页的错误提示。

**提示“自动重试未启动”**

- helper 没启动，或端口不是 16801；
- 先手动运行 `start-retry-service.bat` 看报错；
- 检查 `helperUrl` 是否与 `config.json` 的 `port` 一致。

**任务一直不重试**

- 看日志 `logs/retry-service.log`；
- 如果显示 `HTTP 429`，先确认 `config.json` 里 `useProxy` 是 `false`；Motrix 自带的 aria2 启动参数可能有全局 `--all-proxy`，不显式置空就会一直走代理，部分站点 CDN 会对代理 IP 返回 429，而直连通常正常；
- 如果 `attempts` 到 `maxAttempts`，任务会被标记为“已用尽”，不会再自动试；把 `data/state.json` 里对应任务的 `attempts` 清零，或删除整个文件后重启 helper；
- 如果文件已经存在且大小 > 0，helper 会当成已完成并跳过。

**端口被占用**

改 `config.json` 的 `port`，同时改 Motrix 插件设置里的 `helperUrl`。

**想重置重试计数**

停止 helper，删除 `data\state.json`，再启动。

## 卸载

```powershell
powershell -ExecutionPolicy Bypass -File .\uninstall.ps1
```

连同 helper 目录一起删：

```powershell
powershell -ExecutionPolicy Bypass -File .\uninstall.ps1 -Purge
```

然后重启 Motrix。

## 已验证

- 插件在 Motrix 2.4.3 中显示为“自动重试失败任务 / local.auto-retry”，状态“运行正常”。
- 实测重试可复用原 gid：Motrix 原任务从 `error` 变回 `downloading`，下载完成后写入文件并标记 `completed`。
- 插件 ID 必须使用 `local.auto-retry` 而不是 `motrix.auto-retry`：Motrix 把 `motrix`、`official`、`verified`、`system` 视为保留发布者，社区插件使用这些前缀会被静默忽略。

## 说明与限制

- helper 只监听 `127.0.0.1`，默认不鉴权；本机其他程序可以调用。需要时设置 `apiToken`。
- 不会删除已下载的文件；`continue=true` 会尽量续传。
- 不会修改 Motrix 安装目录，只写插件目录和 `%LOCALAPPDATA%\MotrixAutoRetry`。
- 纯插件方案受 Motrix 官方 API 限制，无法独立完成；这是“插件 + 本地 helper”的组合方案。
- 站点限流、签名过期等错误可能无法靠重试解决；helper 只负责控制频率和退避，不绕过站点限制。
