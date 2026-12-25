"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  let registering = false;
  let csrf = "";
  let registrationKey = null;
  let registrationPayload = null;
  let accounts = [];
  let editingAccount = null;
  let deletingAccount = null;
  let accountRequest = null;
  let accountFingerprint = null;
  let storageReady = false;
  let qrPlatforms = [];
  let domains = [];
  let domainAction = null;
  let domainRefreshing = false;
  let notificationPage = null;
  let notificationBefore = null;
  let notificationRefreshing = false;
  let deliveryPage = null;
  let deliveryRefreshing = false;
  let profileLoading = false;
  let loginOutcome = "";
  function notify(message, error = false) {
    $("notice").textContent = message;
    $("notice").className = error ? "error" : "";
  }
  async function api(path, method = "GET", data, key) {
    const headers = {"Accept": "application/json", "X-Agent-CSRF": csrf};
    if (data !== undefined) headers["Content-Type"] = "application/json";
    if (key) headers["Idempotency-Key"] = key;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch("/agent-api/v1/" + path, {
        method, headers, credentials: "same-origin", cache: "no-store", signal: controller.signal,
        body: data === undefined ? undefined : JSON.stringify(data)
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok || !payload?.success) {
        const error = new Error(payload?.message || "服务暂不可用，请稍后重试");
        error.status = response.status;
        throw error;
      }
      return payload.data;
    } catch (error) {
      if (controller.signal.aborted) throw new Error("请求超时，请稍后重试");
      if (error instanceof TypeError) throw new Error("连接失败，请检查网络后重试");
      throw error;
    } finally {
      clearTimeout(timeout);
    }
  }
  async function refresh() {
    const user = await api("me");
    csrf = user.csrf_token;
    $("auth").hidden = true;
    $("shop").hidden = false;
    $("logout").hidden = false;
    $("shop-host").textContent = user.hostname;
    $("shop-state").textContent = user.domain_status === "active" ? "域名已接入" : "域名接入待完成";
    $("shop-status").textContent = user.status === "active" ? "已创建" : "暂停服务";
    $("setup-store").textContent = user.status !== "active" ? "店铺已暂停，请联系总站" :
      user.domain_status !== "active" ? "推广域名待接入" : user.shop_url ? "店铺入口可用" : "等待总站开放店铺";
    const visit = $("shop-visit");
    visit.hidden = !user.shop_url;
    if (user.shop_url) visit.href = user.shop_url;
    else visit.removeAttribute("href");
    $("contact-form").elements.contact.value = user.contact;
    $("password-form").elements.username.value = user.login_name;
    for (const name of Object.keys(panels)) void loadPanel(name);
  }

  async function enterConsole() {
    if (profileLoading) return;
    profileLoading = true;
    $("auth-inputs").hidden = true;
    $("profile-retry").hidden = true;
    notify("正在打开工作台…");
    try {
      await refresh();
      notify(loginOutcome);
      loginOutcome = "";
    } catch (error) {
      if (error.status === 401) {
        csrf = "";
        loginOutcome = "";
        $("auth-inputs").hidden = false;
        notify("请登录代理账号");
      } else {
        $("profile-retry").hidden = false;
        notify((loginOutcome ? loginOutcome + "，" : "") + "工作台暂未加载，请重试。", true);
      }
    } finally {
      profileLoading = false;
    }
  }
  $("profile-retry").addEventListener("click", enterConsole);

  async function refreshWallet() {
    const [wallet, entries] = await Promise.all([api("wallet"), api("wallet/entries")]);
    $("wallet-available").textContent = wallet.available;
    $("wallet-reserved").textContent = wallet.reserved;
    $("wallet-price").textContent = wallet.delivery_cost_points + " 积分";
    $("wallet-warning").hidden = !wallet.locked;
    $("setup-wallet").textContent = wallet.locked ? "钱包待核对，请联系总站" :
      wallet.available < wallet.delivery_cost_points ? "可用积分低于单次领取所需积分" : "可用积分满足单次领取";
    const tbody = $("wallet-entries").querySelector("tbody");
    tbody.replaceChildren();
    const names = {recharge:"充值",reserve:"冻结",capture:"消费",release:"释放",reversal:"冲正",adjustment:"调整"};
    for (const entry of entries.items) {
      const row = tbody.insertRow();
      for (const value of [names[entry.kind] || entry.kind, entry.available_delta, entry.reserved_delta]) {
        row.insertCell().textContent = String(value);
      }
    }
    if (!entries.items.length) { const cell = tbody.insertRow().insertCell(); cell.colSpan = 3; cell.textContent = "暂无流水"; }
  }

  async function refreshDashboard() {
    const data = await api("dashboard");
    const count = (status, mode) => data.deliveries.filter((item) =>
      item.status === status && (!mode || item.mode === mode)).reduce((total, item) => total + item.count, 0);
    $("dashboard-period").textContent = data.start + " 至 " + data.end + "（UTC）";
    $("dashboard-visits").textContent = data.visitor_sessions_started;
    for (const mode of ["agent", "platform", "original"]) $("dashboard-" + mode).textContent = count("succeeded", mode);
    $("dashboard-problems").textContent = count("failed") + " / " + count("reconciliation");
    $("dashboard-net").textContent = data.net_consumed_points;
    $("dashboard-totals").hidden = false;
  }

  const panels = {dashboard: refreshDashboard, wallet: refreshWallet, accounts: refreshAccounts, domains: refreshDomains,
                  notifications: refreshNotifications, deliveries: refreshDeliveries};
  const loadingPanels = new Map();
  function loadPanel(name, quiet = false) {
    if (loadingPanels.has(name)) return loadingPanels.get(name);
    const section = $("panel-" + name);
    const status = section.querySelector("[role=status]");
    const retry = section.querySelector("button");
    retry.disabled = true;
    if (!quiet) status.textContent = "正在加载…";
    const pending = panels[name]().then(() => {
      status.textContent = "";
      retry.hidden = true;
      return true;
    }).catch((error) => {
      status.textContent = error.message;
      retry.hidden = false;
      if (name === "wallet") $("setup-wallet").textContent = "积分状态暂未加载";
      if (name === "accounts") $("setup-account").textContent = "账号状态暂未加载";
      return false;
    }).finally(() => {
      retry.disabled = false;
      loadingPanels.delete(name);
    });
    loadingPanels.set(name, pending);
    return pending;
  }
  for (const name of Object.keys(panels)) {
    $("panel-" + name).querySelector("button").addEventListener("click", () => loadPanel(name));
  }
  for (const [id, endpoint] of [["resource-inventory", "resources"], ["request-inventory", "requests"]]) {
    const section = $(id);
    const status = section.querySelector("[role=status]");
    const list = section.querySelector("ul");
    const refreshButton = section.querySelector(".inventory-refresh");
    const nextButton = section.querySelector(".inventory-next");
    const backButton = section.querySelector(".inventory-back");
    const filter = section.querySelector("select");
    const requestStates = {pending: "待处理", completed: "已满足", ignored: "已忽略"};
    let nextBefore;
    let cursors = [null];
    let currentFilter = "";
    let loaded = false;
    async function load(pages = [null]) {
      if (refreshButton.disabled) return;
      refreshButton.disabled = nextButton.disabled = backButton.disabled = true;
      if (filter) filter.disabled = true;
      status.textContent = "正在加载…";
      try {
        const query = new URLSearchParams();
        if (pages.at(-1)) query.set("before", pages.at(-1));
        if (filter?.value) query.set("status", filter.value);
        const data = await api(endpoint + (query.toString() ? "?" + query : ""));
        cursors = pages;
        currentFilter = filter?.value || "";
        list.replaceChildren();
        for (const item of data.items) {
          const row = document.createElement("li");
          const name = item.name ?? item.resource_name;
          const detail = item.cloud_name ?? requestStates[item.status] ?? "状态待确认";
          const date = item.status && item.status !== "pending" ? item.updated_at : item.created_at;
          row.textContent = [name, detail, date].filter(Boolean).join(" · ");
          list.append(row);
        }
        status.textContent = data.items.length ? "第 " + cursors.length + " 页" : "暂无记录";
        nextBefore = data.next_before;
        nextButton.hidden = !nextBefore;
        backButton.hidden = cursors.length === 1;
        loaded = true;
      } catch (error) {
        if (filter) filter.value = currentFilter;
        status.textContent = error.message + (loaded ? "，仍显示上次加载的记录" : "");
      } finally {
        refreshButton.disabled = nextButton.disabled = backButton.disabled = false;
        if (filter) filter.disabled = false;
      }
    }
    section.addEventListener("toggle", () => { if (section.open && !loaded) void load(); });
    refreshButton.addEventListener("click", () => load());
    filter?.addEventListener("change", () => load());
    backButton.addEventListener("click", () => load(cursors.slice(0, -1)));
    nextButton.addEventListener("click", () => load([...cursors, nextBefore]));
  }
  async function refreshDeliveries(before = null) {
    if(deliveryRefreshing)return;
    deliveryRefreshing=true;
    $("deliveries-latest").disabled=$("deliveries-older").disabled=true;
    try {
      const result=await api("deliveries"+(before?"?before="+before:""));
      deliveryPage=result;
      const body=$("delivery-history").querySelector("tbody");body.replaceChildren();
      const states={pending:"处理中",succeeded:"成功",failed:"失败",reconciliation:"待核对"};
      for(const item of result.items) {
        const row=body.insertRow();
        for(const value of [new Date(item.created_at*1000).toLocaleString(),item.id,states[item.status]||"状态待确认",item.cost_points])row.insertCell().textContent=String(value);
      }
      if(!result.items.length){const cell=body.insertRow().insertCell();cell.colSpan=4;cell.textContent="暂无领取记录";}
      $("deliveries-older").hidden=!result.next_before;
    } finally {deliveryRefreshing=false;$("deliveries-latest").disabled=$("deliveries-older").disabled=false;}
  }
  $("deliveries-latest").addEventListener("click",()=>refreshDeliveries().catch((error)=>notify(error.message,true)));
  $("deliveries-older").addEventListener("click",()=>{
    if(deliveryPage?.next_before)refreshDeliveries(deliveryPage.next_before).catch((error)=>notify(error.message,true));
  });
  async function refreshNotifications(before = null) {
    if (notificationRefreshing) return;
    notificationRefreshing = true;
    try {
      const result = await api("notifications" + (before ? "?before=" + before : ""));
      notificationPage = result; notificationBefore = before;
      $("notification-count").textContent = result.unread ? "（" + result.unread + " 条未读）" : "";
      const list = $("notification-list"); list.replaceChildren();
      for (const item of result.items) {
        const row = document.createElement("div"); row.className = "notification-row";
        row.dataset.severity = item.severity; row.dataset.unread = String(item.read_at === null);
        const title = document.createElement("span"); title.textContent = item.title;
        const date = document.createElement("time"); date.dateTime = new Date(item.created_at * 1000).toISOString(); date.textContent = new Date(item.created_at * 1000).toLocaleString();
        row.append(title,date); list.append(row);
      }
      if (!result.items.length) { const empty = document.createElement("p"); empty.textContent = "暂无通知"; list.append(empty); }
      $("notifications-read").disabled = !result.items.some((item) => item.read_at === null);
      $("notifications-older").hidden = !result.next_before;
      $("notifications-latest").hidden = before === null;
    } finally { notificationRefreshing = false; }
  }
  $("notifications-read").addEventListener("click", async () => {
    if (!notificationPage?.items.length) return;
    const through = notificationPage.items[0].sequence;
    $("notifications-read").disabled = true;
    try { await api("notifications/read", "POST", {through}); await refreshNotifications(notificationBefore); }
    catch (error) { notify(error.message,true); $("notifications-read").disabled = false; }
  });
  $("notifications-older").addEventListener("click", () => {
    if (notificationPage?.next_before) refreshNotifications(notificationPage.next_before).catch((error) => notify(error.message,true));
  });
  $("notifications-latest").addEventListener("click", () => refreshNotifications().catch((error) => notify(error.message,true)));
  async function refreshDomains() {
    if (domainRefreshing) return;
    domainRefreshing = true;
    try {
      const result = await api("domains");
      domains = result.items;
      $("domains-warning").hidden = result.ingress_ready;
      $("domain-form").querySelector("button").disabled = !result.ingress_ready;
      const list = $("domain-list"); list.replaceChildren();
      const states = {pending_verification:"等待 DNS 验证",verified:"验证通过",provisioning:"HTTPS 接入中",active:"已启用",failed:"验证失败",suspended:"已暂停",detached:"已解绑"};
      for (const domain of domains) {
        const row = document.createElement("div"); row.className = "domain-row"; row.dataset.domainId = String(domain.id);
        const heading = document.createElement("strong"); heading.textContent = domain.hostname;
        const state = document.createElement("span"); state.textContent = states[domain.status] || "状态待确认";
        const reason = document.createElement("small");
        const reasons = {TXT_MISMATCH:"TXT 记录不匹配",DNS_TARGET_MISMATCH:"解析地址未指向平台",DNS_UNAVAILABLE:"DNS 查询暂不可用",TLS_PENDING:"等待有效 HTTPS 证书"};
        reason.textContent = reasons[domain.status_reason] || "";
        row.append(heading, state, reason);
        if (domain.kind === "custom" && domain.status !== "detached") {
          const records = document.createElement("dl");
          for (const [label, value] of [["TXT 主机",domain.txt_name],["TXT 值",domain.txt_value || "需要重置验证"], ...result.ingress_ips.map((ip) => [ip.includes(":") ? "AAAA 地址" : "A 地址", ip])]) {
            const term = document.createElement("dt"); term.textContent = label;
            const content = document.createElement("dd"); content.textContent = value;
            records.append(term, content);
          }
          row.append(records);
          const actions = document.createElement("div"); actions.className = "form-actions";
          for (const [action, label] of [["verify","验证并接入"],["challenge","重置验证"],["detach","解绑域名"]]) {
            const button = document.createElement("button"); button.type = "button"; button.textContent = label; button.dataset.domainAction = action;
            button.disabled = action === "verify" && !result.ingress_ready;
            actions.append(button);
          }
          row.append(actions);
        }
        list.append(row);
      }
    } finally { domainRefreshing = false; }
  }
  $("domain-form").addEventListener("submit", async (event) => {
    event.preventDefault(); const button = event.target.querySelector("button"); button.disabled = true;
    try {
      await api("domains", "POST", {hostname:event.target.elements.hostname.value.trim()});
      event.target.reset(); await refreshDomains(); notify("域名已登记，等待 DNS 验证");
    } catch (error) { notify(error.message, true); }
    finally { button.disabled = false; }
  });
  $("domain-list").addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-domain-action]"); if (!button) return;
    const domain = domains.find((item) => String(item.id) === button.closest(".domain-row").dataset.domainId);
    if (!domain) return;
    const action = button.dataset.domainAction;
    if (action !== "verify") {
      domainAction = {domain, action};
      $("domain-confirm-title").textContent = action === "detach" ? "解绑域名" : "重置域名验证";
      $("domain-confirm-name").textContent = domain.hostname + "：确认后此域名立即停止服务，默认推广域名不受影响。";
      $("domain-confirm-dialog").showModal(); return;
    }
    button.disabled = true;
    try { await api("domains/" + domain.id + "/verify", "POST", {}); notify("域名验证已排队"); }
    catch (error) { notify(error.message, true); }
    finally { button.disabled = false; }
  });
  $("domain-cancel").addEventListener("click", () => $("domain-confirm-dialog").close());
  $("domain-confirm").addEventListener("click", async () => {
    if (!domainAction) return;
    const {domain, action} = domainAction;
    $("domain-confirm").disabled = $("domain-cancel").disabled = true;
    try {
      await api("domains/" + domain.id + (action === "detach" ? "" : "/challenge"), action === "detach" ? "DELETE" : "POST", {});
      $("domain-confirm-dialog").close(); await refreshDomains(); notify(action === "detach" ? "域名已解绑" : "验证记录已重置");
    } catch (error) { notify(error.message, true); }
    finally { $("domain-confirm").disabled = $("domain-cancel").disabled = false; }
  });
  setInterval(() => {
    if (!document.hidden && !$("shop").hidden && !$("domain-confirm-dialog").open) void loadPanel("domains", true);
    if (!document.hidden && !$("shop").hidden && notificationBefore === null) void loadPanel("notifications", true);
  }, 15000);
  async function refreshAccounts() {
    const result = await api("accounts");
    accounts = result.items;
    storageReady = result.credential_storage_ready;
    qrPlatforms = result.qr_login_platforms || [];
    const transferPlatforms = result.transfer_platforms || [];
    const recoveryPlatforms = result.recovery_platforms || [];
    const usable = accounts.filter((account) => account.is_active && account.is_valid && transferPlatforms.includes(account.cloud_name)).length;
    $("setup-account").textContent = !storageReady ? "总站尚未配置账号加密" :
      !transferPlatforms.length ? "当前按原链接交付" : usable ? usable + " 个账号可用于转存" :
        accounts.length ? "请启用并检测已开放平台的账号" : "请配置已开放平台的账号";
    $("account-transfer-platforms").textContent = transferPlatforms.length
      ? "店铺转存已开放：" + transferPlatforms.join("、") : "店铺当前按原链接交付。";
    $("account-recovery-platforms").textContent = recoveryPlatforms.length
      ? "已开放的自动回查：" + recoveryPlatforms.join("、") : "";
    $("accounts-warning").hidden = storageReady;
    $("account-add").disabled = !storageReady;
    const select = $("account-form").elements.cloud_name;
    if (!select.options.length) for (const platform of result.platforms) select.add(new Option(platform, platform));
    updateQrAvailability();
    const list = $("account-list");
    list.replaceChildren();
    if (!accounts.length) { const empty = document.createElement("p"); empty.textContent = "暂无网盘账号"; list.append(empty); }
    for (const account of accounts) {
      const row = document.createElement("div"); row.className = "account-row"; row.dataset.accountId = String(account.id);
      const summary = document.createElement("div"); summary.className = "account-summary";
      const name = document.createElement("strong"); name.textContent = account.account_name;
      const state = document.createElement("small");
      state.textContent = account.cloud_name + " · " + (!account.is_active ? "已停用" : account.is_valid ? "检测通过" : account.invalid_reason || "待检测");
      const identity = document.createElement("small"); identity.textContent = account.username || "";
      summary.append(name, state, identity);
      const actions = document.createElement("div"); actions.className = "account-actions";
      for (const [command, title] of [["inspect", "检测账号"], ["edit", "修改账号"], ["delete", "删除账号"]]) {
        const button = document.createElement("button"); button.type = "button"; button.textContent = title;
        button.dataset.command = command;
        button.disabled = command === "inspect" && (!account.is_active || !storageReady);
        actions.append(button);
      }
      row.append(summary, actions); list.append(row);
    }
  }
  function closeAccountForm() {
    $("account-form").reset(); $("account-form").hidden = true;
    editingAccount = null; accountRequest = accountFingerprint = null;
    $("account-add").disabled = !storageReady;
  }
  function openAccountForm(account) {
    closeAccountForm();
    const form = $("account-form");
    editingAccount = account || null;
    $("account-form-title").textContent = account ? "修改网盘账号" : "添加网盘账号";
    form.elements.cloud_name.disabled = Boolean(account);
    form.elements.credential.required = !account;
    form.elements.credential.placeholder = account ? "不更换凭证时留空" : "";
    form.elements.is_active.closest("label").hidden = !account;
    if (account) {
      form.elements.cloud_name.value = account.cloud_name;
      form.elements.account_name.value = account.account_name;
      form.elements.is_active.checked = Boolean(account.is_active);
    }
    form.hidden = false; $("account-add").disabled = true;
    updateQrAvailability();
    form.elements.account_name.focus();
  }
  $("account-add").addEventListener("click", () => openAccountForm(null));
  $("setup-account-link").addEventListener("click", (event) => {
    if (storageReady && !accounts.length && $("account-form").hidden) {
      event.preventDefault();
      openAccountForm(null);
    }
  });
  $("account-cancel").addEventListener("click", closeAccountForm);
  function updateQrAvailability(){
    const editing=Boolean(editingAccount),supported=storageReady&&qrPlatforms.includes($("account-form").elements.cloud_name.value);
    $("account-qr-open").hidden=editing;$("account-qr-open").disabled=!supported;
    $("account-qr-unavailable").hidden=editing||supported;
  }
  $("account-form").elements.cloud_name.addEventListener("change",updateQrAvailability);
  $("account-qr-open").addEventListener("click",()=>{
    const form=$("account-form"),name=form.elements.account_name;
    if(editingAccount||!name.reportValidity())return;
    document.dispatchEvent(new CustomEvent("agent:qr-open",{detail:{cloud_name:form.elements.cloud_name.value,account_name:name.value,csrf}}));
  });
  document.addEventListener("agent:qr-completed",async()=>{
    closeAccountForm();
    await afterAccountChange("扫码账号已绑定");
  });
  async function afterAccountChange(message, isError = false) {
    // Reload after any earlier read finishes, so its old snapshot cannot repaint after this write.
    await loadingPanels.get("accounts");
    const refreshed = await loadPanel("accounts");
    notify(refreshed ? message : message + "。列表暂未更新，可单独重试加载网盘账号。", isError || !refreshed);
  }
  $("account-list").addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-command]");
    if (!button) return;
    const row = button.closest(".account-row");
    const account = accounts.find((item) => String(item.id) === row.dataset.accountId);
    if (!account) return;
    if (button.dataset.command === "edit") { openAccountForm(account); return; }
    if (button.dataset.command === "delete") {
      deletingAccount = account; $("account-delete-name").textContent = account.account_name;
      $("account-delete-dialog").showModal(); return;
    }
    const controls = Array.from(row.querySelectorAll("button"));
    const previous = controls.map((control) => control.disabled);
    for (const control of controls) control.disabled = true;
    try {
      const result = await api("accounts/" + account.id + "/inspection", "POST", {});
      await afterAccountChange(result.message, !result.verified);
    } catch (error) {
      notify(error.message, true);
      await loadPanel("accounts");
    } finally { controls.forEach((control, index) => { control.disabled = previous[index]; }); }
  });
  $("account-delete-cancel").addEventListener("click", () => $("account-delete-dialog").close());
  $("account-delete-confirm").addEventListener("click", async () => {
    const account = deletingAccount;
    if (!account) return;
    $("account-delete-confirm").disabled = $("account-delete-cancel").disabled = true;
    try {
      await api("accounts/" + account.id, "DELETE", {credential_generation: account.credential_generation});
      $("account-delete-dialog").close(); closeAccountForm();
      await afterAccountChange("账号已删除");
    } catch (error) { $("account-delete-dialog").close(); notify(error.message, true); }
    finally { $("account-delete-confirm").disabled = $("account-delete-cancel").disabled = false; }
  });
  $("account-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.target;
    const controls = Array.from(form.querySelectorAll("button,input,textarea,select"));
    const account = editingAccount;
    const data = {account_name: form.elements.account_name.value};
    if (!account || form.elements.credential.value.trim()) { data.credential = form.elements.credential.value; data.extra_data = null; }
    if (account) data.is_active = form.elements.is_active.checked;
    else data.cloud_name = form.elements.cloud_name.value;
    const previous = controls.map((control) => control.disabled);
    controls.forEach((control) => { control.disabled = true; });
    try {
      if (!account) {
        if (!globalThis.crypto?.subtle || !crypto.randomUUID) throw new Error("请使用 HTTPS 或本机地址管理凭证");
        const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(data)));
        const fingerprint = Array.from(new Uint8Array(bytes), (n) => n.toString(16).padStart(2, "0")).join("");
        if (fingerprint !== accountFingerprint) { accountFingerprint = fingerprint; accountRequest = crypto.randomUUID(); }
        await api("accounts", "POST", data, accountRequest);
      } else {
        await api("accounts/" + account.id, "PATCH", {credential_generation: account.credential_generation, changes: data});
      }
      closeAccountForm(); await afterAccountChange("网盘账号已保存");
    } catch (error) { notify(error.message, true); }
    finally { controls.forEach((control, index) => { control.disabled = previous[index]; }); }
  });
  function mode(value) {
    registering = value;
    $("mode-login").setAttribute("aria-selected", String(!value));
    $("mode-register").setAttribute("aria-selected", String(value));
    $("mode-login").tabIndex = value ? -1 : 0;
    $("mode-register").tabIndex = value ? 0 : -1;
    $("auth-form").setAttribute("aria-labelledby", value ? "mode-register" : "mode-login");
    $("auth-submit").textContent = value ? "注册开店" : "登录";
    const input = $("auth-form").elements.password;
    input.autocomplete = value ? "new-password" : "current-password";
    input.minLength = value ? 12 : 1;
    notify("");
  }
  $("mode-login").addEventListener("click", () => mode(false));
  $("mode-register").addEventListener("click", () => mode(true));
  document.querySelector(".modes").addEventListener("keydown", (event) => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const value = event.key === "Home" ? false : event.key === "End" ? true : !registering;
    mode(value);
    $(value ? "mode-register" : "mode-login").focus();
  });
  $("auth-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.target;
    const isRegistration = registering;
    const data = {login_name: form.elements.login_name.value, password: form.elements.password.value};
    $("auth-submit").disabled = true;
    $("mode-login").disabled = $("mode-register").disabled = true;
    try {
      if (isRegistration) {
        if (!globalThis.crypto?.subtle || !crypto.randomUUID) throw new Error("请使用 HTTPS 或本机地址完成注册");
        const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(data)));
        const fingerprint = Array.from(new Uint8Array(bytes), (n) => n.toString(16).padStart(2, "0")).join("");
        if (registrationPayload !== fingerprint) {
          registrationPayload = fingerprint;
          registrationKey = crypto.randomUUID();
        }
      }
      const result = await api(isRegistration ? "registrations" : "sessions", "POST", data, isRegistration ? registrationKey : undefined);
      csrf = result.csrf_token;
      form.elements.password.value = "";
      registrationPayload = null;
      loginOutcome = isRegistration ? "注册开店成功" : "登录成功";
      await enterConsole();
    } catch (error) { notify(error.message, true); }
    finally { $("auth-submit").disabled = false; $("mode-login").disabled = $("mode-register").disabled = false; }
  });
  $("contact-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = event.target.querySelector("button");
    button.disabled = true;
    try { await api("contact", "PUT", {contact: event.target.elements.contact.value}); notify("联系方式已保存"); }
    catch (error) { notify(error.message, true); }
    finally { button.disabled = false; }
  });
  $("logout").addEventListener("click", async () => {
    $("logout").disabled = true;
    try { await api("session", "DELETE"); location.reload(); }
    catch (error) { notify(error.message, true); $("logout").disabled = false; }
  });
  $("password-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.target;
    if (form.elements.new_password.value !== form.elements.confirmation.value) {
      notify("两次新密码不一致", true);
      return;
    }
    const button = form.querySelector("button");
    button.disabled = true;
    try {
      await api("password", "POST", {old_password: form.elements.old_password.value, new_password: form.elements.new_password.value});
      location.replace("/agent?password_changed=1");
    } catch (error) { notify(error.message, true); }
    finally { button.disabled = false; }
  });
  const codeSettings = $("password-recovery-settings");
  const codeResult = $("recovery-code-result");
  const codeOutput = codeResult.querySelector("input");
  codeSettings.addEventListener("toggle", () => {
    if (!codeSettings.open) {
      $("password-recovery-code-form").reset();
      codeResult.hidden = true;
      codeOutput.value = "";
    }
  });
  $("password-recovery-code-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.target;
    const button = form.querySelector("button");
    button.disabled = true;
    codeResult.hidden = true;
    codeOutput.value = "";
    try {
      const result = await api("password/recovery-code", "POST", {password: form.elements.password.value});
      if (codeSettings.open) {
        codeOutput.value = result.code;
        codeResult.hidden = false;
        codeOutput.focus();
        codeOutput.select();
      }
    } catch (error) { notify(error.message, true); }
    finally { form.elements.password.value = ""; button.disabled = false; }
  });
  $("password-recovery-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const {login_name, recovery_code, new_password, confirmation} = event.target.elements;
    if (new_password.value !== confirmation.value) {
      notify("两次新密码不一致", true);
      return;
    }
    const button = event.target.querySelector("button");
    button.disabled = true;
    try {
      await api("password/recovery", "POST", {login_name: login_name.value.trim(),
        recovery_code: recovery_code.value.trim(), new_password: new_password.value});
      location.replace("/agent?password_changed=1");
    } catch (error) { notify(error.message, true); }
    finally { button.disabled = false; }
  });
  if (document.body.dataset.agentSession === "present") {
    void enterConsole();
  } else if (new URLSearchParams(location.search).get("password_changed") === "1") {
    history.replaceState(null, "", "/agent");
    notify("密码已修改，请重新登录");
  }
})();
