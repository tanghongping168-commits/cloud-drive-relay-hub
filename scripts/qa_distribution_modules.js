async (page) => {
  const current = new URL(page.url());
  const port = current.port;
  if (current.hostname !== "127.0.0.1" || port !== "5101") throw new Error("Use the isolated shop demo on port 5101");
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.context().clearCookies();
  const checked = [];
  for (const theme of ["classic", "aurora", "cinema"]) {
    await page.setViewportSize({width: theme === "classic" ? 1440 : 390, height: 900});
    await page.goto("http://" + theme + ".shops.localhost:" + port + "/");
    await page.getByRole("button", {name: "提交求片", exact: true}).click();
    const form = page.getByRole("dialog", {name: "提交求片"});
    await form.getByLabel("资源名称").fill("隔离测试资源 " + theme);
    await form.getByLabel("联系方式").fill("fixture@example.test");
    await form.getByLabel("需求说明").fill("本地合成备注");
    const keys = [];
    await page.route("**/shop-api/v1/requests", async (route) => {
      keys.push(route.request().headers()["idempotency-key"]);
      if (keys.length === 1) {
        const response = await route.fetch();
        if (response.status() !== 201) throw new Error("求片新增响应错误");
        await route.abort("failed");
      } else await route.continue();
    });
    await form.getByRole("button", {name: "提交需求"}).click();
    await form.getByRole("status").filter({hasText: /Failed to fetch|提交未确认/}).waitFor();
    const replayed = page.waitForResponse((response) => response.url().endsWith("/shop-api/v1/requests"));
    await form.getByRole("button", {name: "提交需求"}).click();
    const response = await replayed;
    if (!keys[0] || keys[0] !== keys[1] || response.status() !== 200) throw new Error("重试未复用原求片");
    await form.getByRole("status").filter({hasText: "需求已提交"}).waitFor();
    await form.getByRole("button", {name: "关闭"}).click();
    await page.unroute("**/shop-api/v1/requests");
    checked.push(theme);
  }

  await page.goto("http://127.0.0.1:" + port + "/agent");
  const login = page.locator("#auth-form");
  await login.locator("[name=login_name]").fill("demo.classic");
  await login.locator("[name=password]").fill("Shop-Isolated-Review-2026");
  await login.getByRole("button", {name: "登录", exact: true}).click();
  await page.locator("#dashboard-visits").filter({hasText: /^1$/}).waitFor();
  await page.getByText("店铺求片记录", {exact: true}).click();
  await page.locator("#request-inventory li").filter({hasText: "隔离测试资源 classic"}).waitFor();
  if (await page.locator("#request-inventory li").count() !== 1
      || (await page.locator("#request-inventory").textContent()).includes("fixture@example.test")) {
    throw new Error("求片记录重复或包含私密信息");
  }
  await page.getByText("设置密码恢复码", {exact: true}).click();
  const issuer = page.locator("#password-recovery-code-form");
  await issuer.getByLabel("当前密码").fill("Shop-Isolated-Review-2026");
  await issuer.getByRole("button", {name: "生成新恢复码"}).click();
  const codeInput = page.locator("#recovery-code-result input");
  await codeInput.waitFor();
  const code = await codeInput.inputValue();
  if (code.length !== 43) throw new Error("恢复码缺失");
  await page.getByRole("button", {name: "退出登录"}).click();
  await page.getByText("使用恢复码找回密码", {exact: true}).click();
  const recovery = page.locator("#password-recovery-form");
  await recovery.locator("[name=login_name]").fill("demo.classic");
  await recovery.locator("[name=recovery_code]").fill(code);
  await recovery.locator("[name=new_password]").fill("New-Isolated-Review-2026");
  await recovery.locator("[name=confirmation]").fill("New-Isolated-Review-2026");
  await recovery.getByRole("button", {name: "重置密码"}).click();
  await page.locator("#notice").filter({hasText: "密码已修改，请重新登录"}).waitFor();
  await login.locator("[name=login_name]").fill("demo.classic");
  await login.locator("[name=password]").fill("New-Isolated-Review-2026");
  await login.getByRole("button", {name: "登录", exact: true}).click();
  await page.getByRole("heading", {name: "店铺概览", exact: true}).waitFor();

  await page.goto("http://127.0.0.1:5102/login");
  await page.locator("input[name=username]").fill("admin");
  await page.locator("input[name=password]").fill("Admin-Isolated-Review-2026");
  await page.locator("button[type=submit]").click();
  await page.waitForURL((url) => !url.pathname.includes("login"));
  await page.goto("http://127.0.0.1:5102/admin/requests");
  await page.getByText("隔离总站求片", {exact: true}).waitFor();
  if (await page.getByText("隔离店铺求片", {exact: true}).isVisible()) throw new Error("旧入口混入了代理数据");
  await page.goto("http://127.0.0.1:5102/admin/distribution");
  const tenant = page.locator("#tenant-rows tr").filter({hasText: "review.agent"});
  await tenant.getByRole("button", {name: "查看详情"}).click();
  await page.getByRole("link", {name: "处理店铺求片"}).click();
  const shopRow = page.locator("#requestTableBody tr").filter({hasText: "隔离店铺求片"});
  await shopRow.getByText("fixture@example.test").waitFor();
  await shopRow.getByTitle("标记为已满足", {exact: true}).click();
  await shopRow.getByText("已满足", {exact: true}).waitFor();
  if (errors.length) throw new Error(errors.join("\n"));
  return {themes: checked, request_retry_and_privacy: true, dashboard: true, password_recovery: true, admin_request_handling: true};
}
