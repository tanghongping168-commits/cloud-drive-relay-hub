// Run against the loopback agent demo and the admin --storage-cleanup-demo only.
async (page) => {
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.context().clearCookies();
  await page.setViewportSize({width: 1440, height: 960});

  let walletRequests = 0;
  await page.route("http://127.0.0.1:5097/agent-api/v1/wallet", (route) => {
    if (++walletRequests > 1) return route.continue();
    return route.fulfill({status: 503, json: {success: false, message: "隔离钱包故障"}});
  });
  await page.goto("http://127.0.0.1:5097/agent");
  await page.locator("#auth-form [name=login_name]").fill("history.review");
  await page.locator("#auth-form [name=password]").fill("History-Isolated-Review-2026");
  await page.locator("#auth-submit").click();
  await page.getByRole("button", {name: "重试加载积分钱包"}).waitFor();
  await page.locator("#panel-wallet [role=status]").filter({hasText: "隔离钱包故障"}).waitFor();
  await page.waitForFunction(() => !document.getElementById("account-add").disabled &&
    !document.querySelector("#domain-form button").disabled &&
    document.querySelector("#delivery-history tbody").rows.length > 1);
  await page.getByRole("button", {name: "重试加载积分钱包"}).click();
  await page.getByRole("button", {name: "重试加载积分钱包"}).waitFor({state: "hidden"});
  await page.locator("#wallet-available").filter({hasText: /^0$/}).waitFor();
  if (walletRequests !== 2) throw new Error("钱包失败后应仅按用户操作重试一次");

  await page.setViewportSize({width: 390, height: 844});
  const fits = await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth);
  if (!fits) throw new Error("移动宽度下代理页面整体横向溢出");

  await page.context().clearCookies();
  await page.setViewportSize({width: 1440, height: 960});
  await page.goto("http://127.0.0.1:5098/login");
  await page.locator("input[name=username]").fill("admin");
  await page.locator("input[name=password]").fill("Admin-Isolated-Review-2026");
  await page.locator("button[type=submit]").click();
  await page.waitForURL((url) => !url.pathname.includes("login"));
  await page.goto("http://127.0.0.1:5098/admin/system-config");
  await page.locator("#storageCleanupScheduleStatus").filter({hasText: "调度进程当前采用每 720 分钟执行"}).waitFor();
  const customConfirm = await page.evaluate(() => typeof window.confirmModal === "function");
  if (!customConfirm) page.once("dialog", (dialog) => dialog.dismiss());
  await page.locator("#runStorageCleanupBtn").click();
  if (customConfirm) {
    const cancel = page.getByRole("dialog", {name: "执行存储清理确认"}).getByRole("button", {name: "取消", exact: true});
    await cancel.waitFor();
    if (!await cancel.evaluate((button) => button === document.activeElement)) throw new Error("清理确认应默认聚焦取消");
    await page.keyboard.press("Enter");
  }
  const before = await page.request.get("http://127.0.0.1:5098/admin/api/storage-cleanup/run");
  if ((await before.json()).run !== null) throw new Error("取消确认后仍登记了清理任务");

  const accepted = page.waitForResponse((response) => response.url().endsWith("/storage-cleanup/run") &&
    response.request().method() === "POST");
  if (!customConfirm) page.once("dialog", (dialog) => dialog.accept());
  await page.locator("#runStorageCleanupBtn").click();
  if (customConfirm) await page.getByRole("button", {name: "提交任务", exact: true}).click();
  const queued = await accepted;
  if (queued.status() !== 202 || (await queued.json()).run.status !== "queued") {
    throw new Error("手动清理没有先排队");
  }
  await page.locator("#storageCleanupRunStatus").filter({hasText: "清理策略已关闭"}).waitFor({timeout: 20000});
  if (errors.length) throw new Error(errors.join("\n"));
  return {agent_panel_retry: true, agent_mobile_layout: true, cleanup_cancel: true, cleanup_queued_and_reported: true};
}
