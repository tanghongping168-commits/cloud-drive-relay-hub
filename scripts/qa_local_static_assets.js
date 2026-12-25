async (page) => {
  const assert = (ok, message) => { if (!ok) throw new Error(message); };
  const origin = new URL(page.url()).origin;
  assert(origin === 'http://127.0.0.1:5032', 'Only the known disposable 5032 acceptance instance is allowed');
  const errors = [], externalAssets = [], localFailures = [], completed = [];
  const finalUrl = 'https://pan.quark.cn/s/qa-local-owned?pwd=abcd';
  let resultUrl = finalUrl;
  const sourceUrl = 'https://pan.quark.cn/s/qa-local-source';
  const observe = (target) => {
    target.on('pageerror', error => errors.push(error.message));
    target.on('response', response => {
      if (response.url().startsWith(origin) && response.status() >= 400 &&
          ['script', 'stylesheet', 'font', 'image'].includes(response.request().resourceType())) localFailures.push(response.url());
    });
  };
  observe(page);
  await page.context().route('**/*', async route => {
    const request = route.request(), url = new URL(request.url());
    if (url.origin === origin) return route.continue();
    if (request.url() === finalUrl && request.isNavigationRequest()) return route.fulfill({body: '<title>Simulated share only</title>'});
    if (['script', 'stylesheet', 'font', 'image'].includes(request.resourceType())) externalAssets.push(request.url());
    return route.abort('blockedbyclient');
  });
  await page.context().clearCookies();
  await page.setViewportSize({width: 1440, height: 1000});
  await page.goto(origin + '/login', {waitUntil: 'networkidle'});
  const checkFonts = async (target) => {
    const result = await target.evaluate(async () => {
      await Promise.all(['900 16px "Font Awesome 6 Free"', '400 16px "Font Awesome 6 Free"', '400 16px "Font Awesome 6 Brands"'].map(value => document.fonts.load(value)));
      return {loaded: ['900 16px "Font Awesome 6 Free"', '400 16px "Font Awesome 6 Free"', '400 16px "Font Awesome 6 Brands"'].every(value => document.fonts.check(value)),
        local: Array.from(document.styleSheets).some(sheet => sheet.href?.includes('/static/vendor/fontawesome/css/all.min.css'))};
    });
    assert(result.loaded && result.local, 'Local font faces failed to load');
  };
  await checkFonts(page);
  await page.locator('input[name=username]').fill('admin');
  await page.locator('input[name=password]').fill('Admin-Isolated-Review-2026');
  await page.locator('button[type=submit]').click();
  await page.waitForURL(url => url.pathname === '/admin/dashboard');
  await checkFonts(page);
  await page.goto(origin + '/admin/frontend-config', {waitUntil: 'networkidle'});
  const preview = await page.locator('div.group.border-2 img[src*="/themes/"]').getAttribute('src');
  const initialTheme = preview.match(/\/themes\/([^/]+)\//)[1];
  const settings = {};
  const read = async path => { const response = await page.request.get(origin + path); assert(response.ok(), 'Read config failed: ' + path); return response.json(); };
  const write = async (path, data, method = 'PUT') => {
    const response = await page.request.fetch(origin + path, {method, data});
    assert(response.ok() && (await response.json()).success, 'Save config failed: ' + path);
  };
  for (const name of ['frontend-link-mode', 'pc-qr-code-config', 'frontend-link-check-config', 'dynamic-transfer-netdisks']) settings[name] = await read('/admin/api/' + name);
  const fixtures = async target => {
    observe(target);
    await target.route('**/api/search_stream?*', route => route.fulfill({contentType: 'text/event-stream', body: 'data: ' + JSON.stringify({type: 'complete', results: [['local', '本地二维码验收', sourceUrl, '夸克网盘']]}) + '\n\n'}));
    await target.route('**/api/view-link', route => route.fulfill({contentType: 'application/json', body: JSON.stringify({url: resultUrl})}));
  };
  const selectors = {
    classic: {button: '.view-button', qr: '#viewResultQrImg', error: '#viewResultQrError', close: '#viewResultModal [data-ui-dismiss=modal]', copy: '#copyViewResultButton', open: '#viewResultQrLink', fallback: '#viewResultLink'},
    aurora: {button: '.action-btn-get', qr: '#auroraModalQrImg', error: '#auroraModalQrError', close: '[data-aurora-modal-close]', copy: '#auroraModalCopyBtn', open: '#auroraModalLink', fallback: '#auroraModalLink'},
    cinema: {button: '.action-btn-get', qr: '#cinemaTransferQrImg', error: '#cinemaTransferQrError', close: '[data-cinema-transfer-close]', copy: '#cinemaTransferCopyBtn', open: '#cinemaTransferLink', fallback: '#cinemaTransferLink'}
  };
  await fixtures(page);
  try {
    await write('/admin/api/frontend-link-mode', {mode: 'view'});
    await write('/admin/api/pc-qr-code-config', {enabled: true});
    await write('/admin/api/frontend-link-check-config', {enable_link_check: false, enabled_check_pans: []});
    await write('/admin/api/dynamic-transfer-netdisks', {enabled_netdisks: ['夸克网盘']});
    for (const theme of ['classic', 'aurora', 'cinema']) {
      const s = selectors[theme];
      await write('/api/theme/switch', {theme_id: theme}, 'POST');
      await page.goto(origin + '/search?q=' + encodeURIComponent('开发验收'), {waitUntil: 'networkidle'});
      if (theme === 'classic') await page.getByRole('button', {name: '开始搜索', exact: true}).click();
      await page.locator(s.button).first().click();
      await page.waitForFunction(selector => { const image = document.querySelector(selector); return image?.complete && image.naturalWidth > 40 && image.src.startsWith('data:image/'); }, s.qr);
      const bitmap = await page.locator(s.qr).evaluate(image => {
        const canvas = document.createElement('canvas'); canvas.width = image.naturalWidth; canvas.height = image.naturalHeight;
        const ctx = canvas.getContext('2d'); ctx.drawImage(image, 0, 0);
        const data = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
        let dark = 0, white = 0;
        for (let i = 0; i < data.length; i += 4) { if (data[i] < 10) dark++; if (data[i] > 245) white++; }
        return {dark, white};
      });
      assert(bitmap.dark > 100 && bitmap.white > bitmap.dark, theme + ': QR is blank or lacks quiet zone');
      assert(await page.locator(s.open).getAttribute('href') === finalUrl, theme + ': QR link is not resolved share');
      await page.screenshot({path: `output/playwright/local-assets-${theme}-desktop.png`, fullPage: true});
      await page.locator(s.close).first().click();
      // A broken local library must not leak a URL or leave the dialog loading.
      await page.route('**/static/js/local_qr.js*', route => route.abort('blockedbyclient'));
      await page.reload({waitUntil: 'networkidle'});
      if (theme === 'classic') await page.getByRole('button', {name: '开始搜索', exact: true}).click();
      await page.locator(s.button).first().click();
      await page.locator(s.error).waitFor({state: 'visible'});
      await page.context().grantPermissions(['clipboard-read', 'clipboard-write'], {origin});
      await page.locator(s.copy).click();
      assert((await page.evaluate(() => navigator.clipboard.readText())).includes(finalUrl), theme + ': fallback copy failed');
      const popupEvent = page.waitForEvent('popup');
      await page.locator(s.fallback).click();
      const popup = await popupEvent; await popup.waitForLoadState();
      assert(popup.url() === finalUrl, theme + ': fallback opens wrong link'); await popup.close();
      await page.setViewportSize({width: 390, height: 844});
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), theme + ': mobile overflow');
      await page.screenshot({path: `output/playwright/local-assets-${theme}-fallback-mobile.png`, fullPage: true});
      await page.unroute('**/static/js/local_qr.js*');
      await page.setViewportSize({width: 1440, height: 1000});
      await page.reload({waitUntil: 'networkidle'});
      if (theme === 'classic') await page.getByRole('button', {name: '开始搜索', exact: true}).click();
      resultUrl = finalUrl + '&name=' + 'x'.repeat(2100);
      await page.locator(s.button).first().click();
      await page.locator(s.error).waitFor({state: 'visible'});
      assert(await page.locator(s.fallback).getAttribute('href') === resultUrl, theme + ': long-link fallback lost URL');
      await page.locator(s.close).first().click();
      resultUrl = finalUrl;
      await page.evaluate(() => { window.qaOriginalQr = window.PanLocalQr; window.PanLocalQr = {toDataURL: () => 'data:image/gif;base64,invalid'}; });
      await page.locator(s.button).first().click();
      await page.locator(s.error).waitFor({state: 'visible'});
      assert(await page.locator(s.copy).isEnabled(), theme + ': broken bitmap disabled copy');
      await page.locator(s.close).first().click();
      await page.evaluate(() => { window.PanLocalQr = window.qaOriginalQr; delete window.qaOriginalQr; });
      await page.locator(s.button).first().click();
      await page.waitForFunction(selector => { const image = document.querySelector(selector); return image?.complete && image.naturalWidth > 40; }, s.qr);
      assert(await page.locator(s.error).isHidden(), theme + ': stale QR failure after recovery');
      await page.locator(s.close).first().click();
      // Exercise a real mobile UA, not only a narrow desktop viewport.
      const mobile = await page.context().browser().newContext({viewport: {width: 390, height: 844}, isMobile: true, hasTouch: true,
        userAgent: 'Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36'});
      try {
        await mobile.route('**/*', route => new URL(route.request().url()).origin === origin ? route.continue() : route.abort('blockedbyclient'));
        const target = await mobile.newPage(); await fixtures(target);
        await target.goto(origin + '/search?q=' + encodeURIComponent('开发验收'), {waitUntil: 'networkidle'});
        if (theme === 'classic') await target.getByRole('button', {name: '开始搜索', exact: true}).click();
        await target.locator(s.button).first().click();
        await target.locator(s.fallback).waitFor({state: 'visible'});
        assert(await target.locator(s.fallback).getAttribute('href') === finalUrl, theme + ': mobile uses wrong resolved link');
        assert(await target.locator(s.qr).isHidden(), theme + ': desktop QR policy applied to mobile');
        assert(await target.evaluate(() => document.documentElement.scrollWidth <= innerWidth), theme + ': mobile UA overflow');
        await target.screenshot({path: `output/playwright/local-assets-${theme}-mobile.png`, fullPage: true});
      } finally { await mobile.close(); }
      completed.push({theme, localBitmap: true, offlineFallback: true, copyAndOpen: true, longUrlAndBrokenImage: true, recovery: true, mobile: true});
    }
    await page.goto(origin + '/docs', {waitUntil: 'networkidle'}); await checkFonts(page);
    assert(errors.length === 0, 'Page errors: ' + errors.join('; '));
    assert(externalAssets.length === 0, 'Remote static dependencies remain: ' + externalAssets.join('; '));
    assert(localFailures.length === 0, 'Local static resources failed: ' + localFailures.join('; '));
    return {passed: true, completed, pageErrors: errors, remoteStaticRequests: externalAssets.length, failedLocalResources: localFailures.length, liveCloudTested: false};
  } finally {
    for (const [name, data] of Object.entries(settings)) {
      const {success, options, ...payload} = data;
      await write('/admin/api/' + name, payload);
    }
    await write('/api/theme/switch', {theme_id: initialTheme}, 'POST');
    await page.context().unroute('**/*');
  }
}
