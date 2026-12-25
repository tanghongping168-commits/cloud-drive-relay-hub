async (page) => {
  const local = 'http://127.0.0.1:5104';
  const state = async () => (await page.request.get(local + '/qa-state')).json();
  const before = await state();
  if (!before.wallets?.classic || before.response_loss_review !== false) throw new Error('Use isolated --workflow-review on 5104');
  const errors = [];
  const checked = [];
  page.on('pageerror', error => errors.push(error.message));
  let submits = 0;
  page.on('request', req => {
    if (req.method() === 'POST' && req.url().endsWith('/shop-api/v1/deliveries')) submits++;
  });
  await page.context().clearCookies();
  for (const theme of ['classic', 'aurora', 'cinema']) {
    const shop = 'http://' + theme + '.shops.localhost:5104/';
    const start = await state();
    await page.setViewportSize({width: 390, height: 844});
    await page.goto(shop + '?q=隔离无结果');
    await page.getByRole('button', {name: '用此关键词求片'}).click();
    const request = page.locator('#shopRequestForm');
    if (await request.getByLabel('资源名称').inputValue() !== '隔离无结果') throw new Error('Missing keyword');
    await request.getByLabel('资源名称').fill('本次测试 ' + theme);
    await request.getByLabel('联系方式').fill('private@example.test');
    await page.locator('#shopRequestClose').click();
    await page.locator('#shopRequestOpen').click();
    if (await request.getByLabel('资源名称').inputValue() !== '本次测试 ' + theme) throw new Error('Lost draft');
    await request.getByRole('button', {name: '提交需求'}).click();
    await page.locator('#shopRequestProgress').click();
    const list = page.locator('#shopHistoryList');
    await list.filter({hasText: '待处理'}).waitFor();
    if ((await list.textContent()).includes('private') || await list.locator('li').count() !== 1) throw new Error('Bad request projection');
    await page.locator('#shopHistoryClose').click();
    await page.goto(shop + '?q=领取验证');
    const rows = page.locator('.shop-result');
    await rows.nth(1).waitFor();
    const links = [];
    for (const i of [0, 1, 0]) {
      await rows.nth(i).getByRole('button').click();
      await page.locator('#shopDeliveryStatus').filter({hasText: '资源已就绪'}).waitFor();
      links.push(await page.locator('#shopDeliveryUrl').inputValue());
      await page.locator('#shopDeliveryClose').click();
    }
    if (links[0] === links[1] || links[0] !== links[2]) throw new Error('Wrong receipt after switching rows: ' + theme);
    if (await rows.getByRole('button', {name: '查看链接'}).count() !== 2) throw new Error('Previous result lost');
    if (!await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)) throw new Error('Mobile overflow: ' + theme);
    // A new tab shares the visitor cookie but has no sessionStorage receipt.
    const fresh = await page.context().newPage();
    fresh.on('pageerror', error => errors.push(error.message));
    await fresh.setViewportSize({width: 390, height: 844});
    await fresh.goto(shop);
    let historyAttempts = 0;
    await fresh.route('**/shop-api/v1/deliveries', route => ++historyAttempts === 1
      ? route.fulfill({status: 503, json: {success: false}}) : route.continue());
    await fresh.locator('#shopHistoryOpen').click();
    await fresh.locator('#shopHistoryRefresh').filter({hasText: '重试'}).click();
    const history = fresh.locator('#shopHistoryList li');
    await history.nth(1).waitFor();
    if (await history.count() !== 2 || historyAttempts !== 2) throw new Error('History recovery failed');
    await fresh.screenshot({path: 'output/playwright/workflow-20261212-' + theme + '-history.png'});
    if (!await fresh.locator('#shopHistoryDialog').evaluate(node => node.scrollWidth <= node.clientWidth)) throw new Error('History overflow');
    await history.filter({hasText: '多租户'}).getByRole('button').click();
    await fresh.locator('#shopDeliveryStatus').filter({hasText: '资源已就绪'}).waitFor();
    if (await fresh.locator('#shopDeliveryUrl').inputValue() !== links[0]) throw new Error('GET returned another result');
    await fresh.close();
    const end = await state();
    if (end.deliveries !== start.deliveries + 2 || end.captures !== start.captures + 2
        || end.wallets[theme].available !== start.wallets[theme].available - 2) throw new Error('Unexpected ledger change: ' + theme);
    checked.push({theme, deliveries: 2, captures: 2, repeatCapture: 0});
  }
  if (errors.length || submits !== 6) throw new Error('Unexpected POST count or JS error: ' + submits + ' ' + errors.join(','));
  return {checked, submits, draftRestored: true, requestProgress: true, historyRetryAcrossTabs: true, errors};
}
