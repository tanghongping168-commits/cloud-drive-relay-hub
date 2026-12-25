"use strict";
((global) => {
  function mount({root, base, selection, fetcher = global.fetch.bind(global)}) {
    const panel = document.getElementById("report-exports");
    if (!panel) return null;
    const $ = id => document.getElementById(id);
    const statuses = {queued:"排队中",running:"生成中",ready:"可下载",failed:"失败",cancelled:"已取消",expired:"已过期"};
    const datasets = {deliveries:"领取记录",ledger:"积分流水",actions:"总站审计"};
    const failures = {EXPORT_TOO_LARGE:"文件超限，请缩小筛选范围",EXPORT_TIMEOUT:"生成超时，请缩小范围",
      EXPORT_STORAGE_FULL:"存储空间不足，请联系管理员",EXPORT_RETRY_EXHAUSTED:"任务多次中断，请重新生成",
      EXPORT_WAL_REQUIRED:"数据库未满足导出条件，请联系管理员",AUTH_REQUIRED:"创建者身份已失效",
      EXPORT_STOPPED:"服务已停止本次生成，请重新生成",EXPORT_UNAVAILABLE:"服务暂不可用，请重新生成"};
    const key = "distribution-export:" + root.dataset.exportOwner;
    let intent = null, busy = false, timer = null, alive = true, next = null, page = null;
    function note(text) { $("export-message").textContent = text; }
    function save() {
      try {
        if (intent) sessionStorage.setItem(key, JSON.stringify(intent)); else sessionStorage.removeItem(key);
      } catch (_) { if (intent) note("浏览器未保存提交恢复信息，重试前请保持本页打开"); }
    }
    function validIntent(value) {
      return value && typeof value.key === "string" && /^[A-Za-z0-9_-]{16,128}$/.test(value.key)
        && Object.hasOwn(datasets,value.body?.dataset) && value.body.filters && typeof value.body.filters === "object"
        && !Array.isArray(value.body.filters) && Object.values(value.body.filters).every(v => typeof v === "string" && v.length <= 256);
    }
    try {
      const stored = sessionStorage.getItem(key);
      if (stored && stored.length <= 8192) {
        const value = JSON.parse(stored);
        if (validIntent(value)) intent = value;
      }
    } catch (_) {}
    function controls() {
      $("export-create").disabled = busy;
      $("export-create").textContent = intent ? "重试提交" : "后台导出";
      $("export-abandon").hidden = !intent;
      $("export-abandon").disabled = busy;
      $("export-refresh").disabled = busy;
      $("export-older").disabled = busy || !next;
      panel.setAttribute("aria-busy", String(busy));
    }
    async function request(suffix, {body, requestKey} = {}) {
      const headers = {Accept:"application/json"};
      if (body !== undefined) {
        headers["Content-Type"] = "application/json";
        headers[root.dataset.admin === "true" ? "X-Distribution-Admin-CSRF" : "X-Agent-CSRF"] = root.dataset.exportCsrf;
        if (requestKey) headers["Idempotency-Key"] = requestKey;
      }
      const response = await fetcher(base + suffix, {method:body === undefined ? "GET" : "POST", headers,
        ...(body === undefined ? {} : {body:JSON.stringify(body)}), credentials:"same-origin", cache:"no-store", signal:AbortSignal.timeout(15000)});
      const payload = await response.json();
      if (!response.ok || !payload.success) throw new Error(payload.message || "导出服务暂不可用");
      return payload.data;
    }
    function button(label, icon, callback) {
      const element = document.createElement("button");
      element.type = "button";
      element.title = label;
      element.setAttribute("aria-label", label);
      const glyph = document.createElement("i");
      glyph.className = "fas fa-" + icon;
      glyph.setAttribute("aria-hidden", "true");
      element.append(glyph);
      element.addEventListener("click", callback);
      return element;
    }
    function render(data) {
      if (!Array.isArray(data.items) || data.items.length > 20) throw new Error("导出记录响应无效");
      const body = $("export-rows");
      body.replaceChildren();
      for (const job of data.items) {
        if (!/^[a-f0-9]{32}$/.test(job.id) || !Object.hasOwn(datasets,job.dataset) || !Object.hasOwn(statuses,job.status)) throw new Error("导出记录响应无效");
        const row = body.insertRow();
        const values = [new Date(job.created_at * 1000).toISOString().replace("T"," ").slice(0,19),
          datasets[job.dataset], statuses[job.status], String(job.rows),
          job.expires_at ? new Date(job.expires_at * 1000).toISOString().replace("T"," ").slice(0,19) : "-"];
        for (const value of values) row.insertCell().textContent = value;
        if (job.status === "failed") row.children[2].textContent += "：" + (failures[job.error_code] || "生成失败，请重新生成或联系管理员");
        const actions = row.insertCell();
        actions.className = "export-actions";
        if (job.status === "ready") {
          const link = document.createElement("a");
          link.href = base + "/" + job.id + "/download";
          link.textContent = "下载 CSV";
          link.setAttribute("download", "");
          actions.append(link);
        }
        if (["queued","running"].includes(job.status)) {
          actions.append(button("取消导出", "xmark", () => cancel(job)));
        } else {
          actions.append(button("重新生成", "rotate-right", () => {
            if (busy || intent) { note("仍有未确认的提交，请先处理重试"); return; }
            const filters = {...job.filters, snapshot:job.snapshot};
            if (root.dataset.admin === "true" && job.tenant_id) filters.tenant_id = job.tenant_id;
            submit({dataset:job.dataset, filters});
          }));
          if (job.error_code) actions.title = String(job.error_code);
        }
      }
      if (!data.items.length) {
        const cell = body.insertRow().insertCell();
        cell.colSpan = 6; cell.textContent = "暂无导出任务";
      }
      next = typeof data.next_before === "string" && /^[0-9]{1,19}$/.test(data.next_before) ? data.next_before : null;
      if (timer) clearTimeout(timer);
      timer = null;
      if (!page && !document.hidden && data.items.some(job => ["queued","running"].includes(job.status)))
        timer = setTimeout(() => load(null), 5000);
    }
    async function load(before = null) {
      if (busy || !alive) return;
      busy = true; controls();
      if (timer) clearTimeout(timer);
      timer = null;
      try {
        const data = await request(before ? "?before=" + encodeURIComponent(before) : "");
        if (alive) { page = before; render(data); }
      } catch (error) { if (alive) note(error.message); }
      finally { busy = false; if (alive) controls(); }
    }
    async function submit(body) {
      if (busy || !alive) return;
      if (!intent) {
        if (!body) {
          const chosen = selection();
          body = {dataset:chosen.dataset, filters:Object.fromEntries(chosen.params)};
        }
        intent = {key:crypto.randomUUID(), body}; save();
      }
      busy = true; controls();
      try {
        await request("", {body:intent.body, requestKey:intent.key});
        intent = null; save(); note("导出任务已提交");
      } catch (error) { note(error.message); }
      finally { busy = false; if (alive) controls(); }
      if (alive) await load(null);
    }
    async function cancel(job) {
      if (busy || !alive) return;
      busy = true; controls();
      try { await request("/" + job.id + "/cancel", {body:{}}); note("已请求取消"); }
      catch (error) { note(error.message); }
      finally { busy = false; if (alive) controls(); }
      if (alive) await load(page);
    }
    $("export-create").addEventListener("click", () => submit());
    $("export-abandon").addEventListener("click", () => { intent = null; save(); controls(); note("已放弃重试；原任务仍可能存在"); load(null); });
    $("export-refresh").addEventListener("click", () => load(null));
    $("export-older").addEventListener("click", () => load(next));
    document.addEventListener("visibilitychange", () => {
      if (timer) clearTimeout(timer);
      timer = null;
      if (!document.hidden && !page) load(null);
    });
    function close() { alive = false; if (timer) clearTimeout(timer); timer = null; }
    global.addEventListener("pagehide", close, {once:true});
    global.addEventListener("pageshow", () => {
      if (!alive) { alive = true; load(null); }
    });
    controls(); load(null);
    return {load, submit, close};
  }
  if (typeof module !== "undefined" && module.exports) module.exports = {mount};
  else global.mountReportExports = mount;
})(globalThis);
