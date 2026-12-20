import {
  commands,
  config,
  hooks,
  http,
  log,
  notify,
  storage,
} from "motrix:plugin-api";

const PLUGIN_ID = "local.auto-retry";
const DEFAULT_HELPER = "http://127.0.0.1:16801";
const CACHE_PREFIX = "task:";

// Motrix 的 storage.get() 返回 { value, version }，这里统一取出 value。
async function readStored(key) {
  const raw = await storage.get(key);
  if (raw && typeof raw === "object" && "value" in raw) {
    return raw.value;
  }
  return raw;
}

async function getHelperBase() {
  let value = "";
  try {
    value = await config.get("helperUrl");
  } catch (err) {
    log.warn("读取 helperUrl 失败", { err: String(err) });
  }
  const base = typeof value === "string" && value.trim() ? value.trim() : DEFAULT_HELPER;
  return base.replace(/\/+$/, "");
}

async function helperRequest(path, payload, method = "GET") {
  const base = await getHelperBase();
  const init = {
    method,
    url: base + path,
    responseType: "text",
    timeoutMs: 3500,
  };
  if (method !== "GET" && payload !== undefined) {
    init.body = { type: "json", data: payload };
  }
  const res = await http.request(init);
  let data = null;
  try {
    data = JSON.parse(res.body);
  } catch (err) {
    data = { raw: String(res.body || "").slice(0, 500) };
  }
  const ok = res.status >= 200 && res.status < 300;
  return { ok, status: res.status, data };
}

async function saveTaskCache(ctx) {
  if (ctx.type !== "http" || !Array.isArray(ctx.uris) || ctx.uris.length === 0) {
    return;
  }
  try {
    await storage.set(CACHE_PREFIX + ctx.taskId, {
      uris: ctx.uris.slice(0, 4),
      saveDir: ctx.saveDir || "",
      filename: ctx.filename || "",
      headers: Array.isArray(ctx.headers) ? ctx.headers.slice(0, 8) : [],
      proxy: ctx.proxy || null,
      at: Date.now(),
    });
  } catch (err) {
    log.warn("缓存任务信息失败", { taskId: ctx.taskId, err: String(err) });
  }
}

hooks.beforeCreate(async (ctx) => {
  await saveTaskCache(ctx);
  return ctx;
});

hooks.onError(async (ctx) => {
  const task = ctx.task || {};
  const taskId = ctx.taskId || task.id || "";
  if (!taskId) {
    return ctx;
  }
  let cached = null;
  try {
    cached = await readStored(CACHE_PREFIX + taskId);
  } catch (err) {
    cached = null;
  }
  const body = {
    taskId,
    name: task.name || (cached && cached.filename) || "",
    error: {
      code: (ctx.error && ctx.error.code) || "",
      message: (ctx.error && ctx.error.message) || "",
    },
    source: "onError",
    at: Date.now(),
  };
  try {
    const result = await helperRequest("/retry", body, "POST");
    if (result.ok && result.data && result.data.ok) {
      log.info("已把失败任务交给重试服务", { taskId, queued: result.data.queued });
    } else {
      log.warn("重试服务未接受任务", { taskId, status: result.status, data: result.data });
      if (await config.get("notifyOnError")) {
        await notify.show({
          title: "自动重试未启动",
          body: "重试服务未运行，请先启动 retry_service.py。",
          icon: "error",
          urgency: "normal",
        });
      }
    }
  } catch (err) {
    log.warn("连接重试服务失败", { taskId, err: String(err) });
    if (await config.get("notifyOnError")) {
      await notify.show({
        title: "自动重试未启动",
        body: "无法连接 127.0.0.1:16801，请确认重试服务已启动。",
        icon: "error",
        urgency: "normal",
      });
    }
  }
  return ctx;
});

commands.register(`${PLUGIN_ID}.scan`, async () => {
  try {
    const result = await helperRequest("/scan", { source: "command" }, "POST");
    return {
      ok: Boolean(result.ok),
      queued: Number((result.data && result.data.queued) || 0),
      message: result.ok ? "已提交扫描" : "重试服务未启动",
    };
  } catch (err) {
    log.warn("手动扫描失败", { err: String(err) });
    return { ok: false, queued: 0, message: "连接重试服务失败" };
  }
});

commands.register(`${PLUGIN_ID}.status`, async () => {
  try {
    const result = await helperRequest("/status", undefined, "GET");
    const data = result.data || {};
    return {
      ok: Boolean(result.ok),
      message: result.ok
        ? `队列 ${data.queue || 0}，跟踪 ${data.tracked || 0}，已尝试 ${data.attempts || 0}`
        : "重试服务未启动",
    };
  } catch (err) {
    log.warn("查询状态失败", { err: String(err) });
    return { ok: false, message: "连接重试服务失败" };
  }
});


