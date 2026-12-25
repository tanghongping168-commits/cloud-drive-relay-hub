async (page) => {
  const local = new URL(page.url());
  if (local.hostname !== "127.0.0.1" || local.port !== "5104") throw new Error("Use the isolated workflow demo on port 5104");
  const state = async () => (await page.request.get(local.origin + "/qa-state")).json();
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.context().clearCookies();
  const themes = [];
  for (const theme of ["classic", "aurora", "cinema"]) {
    await page.setViewportSize({width: theme === "classic" ? 1440 : 390, height: 880});
    let bootstrapAttempts = 0;
    await page.route("**/shop-api/v1/bootstrap", route => ++bootstrapAttempts === 1
      ? route.fulfill({status: 503, json: {success: false, message: "隔离初始化故障"}}) : route.continue());
    const base = "http://" + theme + ".shops.localhost:5104";
    await page.goto(base + "/?q=原查询");
    await page.locator("#shopSearchRetry").click();
    await page.getByRole("button", {name: "获取资源", exact: true}).first().waitFor();
    await page.locator("#shopSearchStop").click();
    const summary = page.locator("#resultCountText, #resultSummaryText");
    await summary.filter({hasText: "已停止搜索"}).waitFor();
    if (await page.locator(".shop-result").count() !== 1 || bootstrapAttempts !== 2) {
      throw new Error("初始化重试或停止后保留已返回结果失败");
    }
    await page.unroute("**/shop-api/v1/bootstrap");
    const input = page.locator("#searchInput, #resultsSearchInput");
    await input.fill("复查查询");
    await input.press("Enter");
    await page.waitForURL(url => url.searchParams.get("q") === "复查查询");
    const first = page.getByRole("button", {name: "获取资源", exact: true}).first();
    await first.waitFor();
    await page.locator("#shopSearchStop").waitFor({state: "hidden"});
    const before = await state();
    await first.click();
    await page.locator("#shopDeliveryClose").click();
    await page.locator("#shopRecentDelivery").click();
    await page.getByText("资源已就绪", {exact: true}).waitFor();
    await page.locator("#shopDeliveryClose").click();
    await page.getByRole("button", {name: "查看链接", exact: true}).first().click();
    await page.getByText("资源已就绪", {exact: true}).waitFor();
    const savedBefore = await state();
    if (savedBefore.deliveries !== before.deliveries + 1 || savedBefore.captures !== before.captures + 1) {
      throw new Error("回看领取应复用订单和积分流水");
    }
    await page.locator("#shopDeliveryRenew").click();
    await page.getByText("资源已就绪", {exact: true}).waitFor();
    const afterNew = await state();
    if (afterNew.deliveries !== before.deliveries + 2 || afterNew.captures !== before.captures + 2) {
      throw new Error("发起新领取应新增恰好一笔积分流水");
    }
    await page.reload();
    await page.locator("#shopRecentDelivery").filter({hasText: "查看上次领取"}).waitFor();
    const oldRequest = page.waitForResponse(response => /\/shop-api\/v1\/deliveries\/[0-9a-f]+$/.test(response.url())
      && response.request().method() === "GET");
    await page.locator("#shopRecentDelivery").click();
    await oldRequest;
    await page.getByText("资源已就绪", {exact: true}).waitFor();
    if ((await state()).deliveries !== afterNew.deliveries) throw new Error("重载后回看不应产生新领取");
    await page.locator("#shopSearchStop").waitFor({state: "hidden"});
    if (!await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)) throw new Error("页面横向溢出");
    themes.push(theme);
  }

  let loginWrites = 0;
  let profileReads = 0;
  page.on("request", request => {
    if (request.url().endsWith("/agent-api/v1/sessions") && request.method() === "POST") loginWrites++;
  });
  await page.route("**/agent-api/v1/me", route => ++profileReads === 1
    ? route.fulfill({status: 503, json: {success: false}}) : route.continue());
  await page.goto(local.origin + "/agent");
  await page.locator("#auth-form input[name=login_name]").fill("demo.classic");
  await page.locator("#auth-form input[name=password]").fill("Shop-Isolated-Review-2026");
  await page.locator("#auth-submit").click();
  await page.locator("#notice").filter({hasText: "登录成功，工作台暂未加载"}).waitFor();
  await page.locator("#profile-retry").click();
  await page.getByRole("heading", {name: "店铺概览"}).waitFor();
  if (loginWrites !== 1 || profileReads !== 2) throw new Error("重试打开后台重新提交了登录");
  const preview = page.getByRole("link", {name: "打开我的店铺"});
  const opened = page.waitForEvent("popup");
  await preview.click();
  const shop = await opened;
  await shop.waitForLoadState();
  if (shop.url() !== "http://classic.shops.localhost:5104/") throw new Error("打开的店铺地址与已验证归属不匹配");
  await shop.close();
  await page.locator("#setup-account").filter({hasText: "可用于转存"}).waitFor();

  let refreshFailure = false;
  let accountWrites = 0;
  await page.route("**/agent-api/v1/accounts", async route => {
    if (route.request().method() === "POST") {
      const response = await route.fetch();
      if (response.status() !== 201) throw new Error("模拟账号写入没有成功");
      accountWrites++;
      refreshFailure = true;
      await route.fulfill({response});
    } else if (refreshFailure) {
      refreshFailure = false;
      await route.fulfill({status: 503, json: {success: false}});
    } else await route.continue();
  });
  await page.getByRole("button", {name: "添加网盘账号", exact: true}).click();
  const form = page.locator("#account-form");
  await form.getByLabel("账号备注").fill("合成流程复验账号");
  await form.getByLabel("网盘凭证").fill("isolated-never-a-real-credential");
  await form.getByRole("button", {name: "保存账号", exact: true}).click();
  await page.locator("#notice").filter({hasText: "网盘账号已保存。列表暂未更新"}).waitFor();
  await page.getByRole("button", {name: "重试加载网盘账号"}).click();
  await page.getByText("合成流程复验账号", {exact: true}).waitFor();
  if (accountWrites !== 1 || errors.length) throw new Error("发现重复写入或浏览器脚本错误");
  return {themes, searchRetryAndStop: true, receiptReadOnlyReplay: true, explicitNewClaim: true,
          consoleRetryWithoutLogin: true, opensVerifiedShop: true, accountRefreshWithoutWrite: true};
}
