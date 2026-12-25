(() => {
  'use strict';
  document.body.classList.add('distribution-shop');
  const byId = (id) => document.getElementById(id);
  const input = byId('searchInput') || byId('resultsSearchInput');
  const initialQuery = input.value.trim();
  const results = byId('resultContainer') || byId('resultsList');
  const summary = byId('resultCountText') || byId('resultSummaryText');
  const dialog = byId('shopDeliveryDialog');
  const status = byId('shopDeliveryStatus');
  const content = byId('shopDeliveryResult');
  const retry = byId('shopDeliveryRetry');
  const link = byId('shopDeliveryUrl');
  const open = byId('shopDeliveryOpen');
  const qr = byId('shopDeliveryQr');
  const stopSearch = byId('shopSearchStop');
  const retrySearch = byId('shopSearchRetry');
  const recentDelivery = byId('shopRecentDelivery');
  const renewDelivery = byId('shopDeliveryRenew');
  const recoverySearch = byId('shopDeliverySearch');
  const resultButtons = new Map();
  const receipts = new Map();
  const storageKey = 'shop-pending-delivery-v1';
  let csrf = '';
  let sessionRequest;
  let items = [];
  let selectedCloud = '';
  let searchSequence = 0;
  let searchController;
  let searchInProgress = false;
  let searchFeedback = '';
  let searchedQuery = '';
  let streamEnabled = false;
  let operation = null;
  // Reading an older receipt must never replace the last submit or its retry key.
  let viewing = null;
  let running = false;
  let finalResult = null;
  let expiryTimer;
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const store = () => {
    try {
      if (operation) sessionStorage.setItem(storageKey, JSON.stringify(operation));
      else sessionStorage.removeItem(storageKey);
    } catch (_) { /* Storage can be disabled; in-memory retry is still stable. */ }
  };

  async function api(path, options = {}) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 60000);
    const onAbort = () => controller.abort();
    if (options.signal?.aborted) controller.abort();
    else options.signal?.addEventListener('abort', onAbort, { once: true });
    try {
      const response = await fetch(path, { credentials: 'same-origin', ...options,
        headers: { 'Content-Type': 'application/json', ...(csrf ? { 'X-CSRF-Token': csrf } : {}), ...options.headers },
        signal: controller.signal });
      const body = await response.json().catch(() => null);
      if (!response.ok || !body?.success) {
        const error = new Error(body?.message || '请求失败，请稍后重试');
        error.code = body?.code;
        if (['VISITOR_EXPIRED', 'INVALID_TOKEN', 'CSRF_FAILED'].includes(error.code)) csrf = '';
        throw error;
      }
      return body.data;
    } catch (error) {
      if (error.name === 'AbortError') throw new Error('请求超时，请稍后重试');
      throw error;
    } finally { clearTimeout(timer); options.signal?.removeEventListener('abort', onAbort); }
  }

  function ensureSession() {
    if (sessionRequest) return sessionRequest;
    if (csrf) return Promise.resolve();
    sessionRequest = (async () => {
      const session = await api('/shop-api/v1/session', {method: 'POST', body: '{}'});
      const config = await api('/shop-api/v1/bootstrap');
      csrf = session.csrf_token;
      streamEnabled = config.search?.stream === true;
      window.ENABLE_PC_QR_CODE = config.pc_qr_code === true;
    })().finally(() => { sessionRequest = null; });
    return sessionRequest;
  }

  function publicItems(batch) {
    if (!Array.isArray(batch) || batch.length > 50) throw new Error('搜索结果格式无效');
    return batch.map((item) => {
      if (!item || typeof item.result_id !== 'string' || !/^[a-f0-9]{64}$/.test(item.result_id)
          || typeof item.title !== 'string' || [...item.title].length > 1024 || typeof item.cloud_name !== 'string'
          || !Number.isSafeInteger(item.expires_at)) throw new Error('搜索结果格式无效');
      return {result_id: item.result_id, title: item.title, cloud_name: item.cloud_name, expires_at: item.expires_at};
    });
  }

  async function searchUpdates(query, signal, update) {
    if (!streamEnabled || typeof window.EventSource !== 'function') {
      const data = await api(`/shop-api/v1/search?q=${encodeURIComponent(query)}`, {signal});
      update(publicItems(data.items));
      return;
    }
    // Native EventSource handles SSE framing/UTF-8. Close on every terminal
    // path so automatic reconnect cannot consume a second search budget.
    return new Promise((resolve, reject) => {
      const source = new window.EventSource(`/shop-api/v1/search/stream?q=${encodeURIComponent(query)}`);
      let settled = false;
      let count = 0;
      let started = false;
      const finish = (error) => {
        if (settled) return;
        settled = true;
        source.close();
        clearTimeout(timer);
        signal.removeEventListener('abort', abort);
        if (error) reject(error);
        else resolve();
      };
      const abort = () => finish(new Error('搜索已取消'));
      const timer = setTimeout(() => finish(new Error('搜索超时，请稍后重试')), 60000);
      signal.addEventListener('abort', abort, {once: true});
      if (signal.aborted) { abort(); return; }
      source.onmessage = (event) => {
        if (settled) return;
        try {
          const data = JSON.parse(event.data);
          if (!data || typeof data !== 'object') throw new Error('搜索响应格式无效');
          if (data.type === 'start' && !started) started = true;
          else if (data.type === 'update' && started) {
            const batch = publicItems(data.items);
            count += batch.length;
            if (count > 50) throw new Error('搜索结果数量异常');
            update(batch);
          } else if (data.type === 'complete' && started && data.count === count) finish();
          else if (data.type === 'error') {
            const error = new Error(['VISITOR_EXPIRED', 'SHOP_UNAVAILABLE', 'KEYWORD_BLOCKED', 'SEARCH_FAILED'].includes(data.code)
              ? data.message : '搜索暂不可用，请稍后重试');
            error.code = data.code;
            finish(error);
          } else throw new Error('搜索响应格式无效');
        } catch (error) { finish(error); }
      };
      source.onerror = () => {
        const error = new Error('搜索连接中断或服务繁忙，请稍后重试');
        error.sessionUncertain = true;
        finish(error);
      };
    });
  }

  function safeUrl(value) {
    if (typeof value !== 'string' || value.length > 4096 || /[\s<>\x00-\x1f\x7f]/.test(value)) throw new Error('领取结果格式无效');
    const parsed = new URL(value);
    if (!['https:', 'http:', 'magnet:', 'thunder:', 'ed2k:'].includes(parsed.protocol) || parsed.username || parsed.password) throw new Error('领取结果格式无效');
    return value;
  }

  function clearResult() {
    clearTimeout(expiryTimer);
    content.hidden = true;
    link.value = '';
    open.removeAttribute('href');
    qr.hidden = true;
    qr.removeAttribute('src');
    finalResult = null;
  }

  function displayResult(data) {
    const url = safeUrl(data.url);
    if (!Number.isSafeInteger(data.replay_until)) throw new Error('领取结果有效期无效');
    clearResult();
    finalResult = data;
    viewing.status = 'succeeded';
    viewing.replayUntil = data.replay_until;
    if (viewing === operation) store();
    if (items.some(item => item.result_id === viewing.resultId)) receipts.set(viewing.resultId, viewing);
    if (!stillValid()) return;
    link.value = url;
    open.href = url;
    content.hidden = false;
    retry.hidden = true;
    status.textContent = '资源已就绪';
    const expiry = byId('shopDeliveryExpiry');
    if (expiry) expiry.textContent = '此记录可回看到 ' + new Date(data.replay_until * 1000).toLocaleTimeString() + '，回看不会重新领取。';
    const checkExpiry = () => {
      if (stillValid()) expiryTimer = setTimeout(checkExpiry, Math.min(300000, data.replay_until * 1000 - Date.now() + 10));
    };
    checkExpiry();
    if (window.qrcode && window.ENABLE_PC_QR_CODE && window.matchMedia('(min-width: 768px)').matches) {
      try {
        window.qrcode.stringToBytes = window.qrcode.stringToBytesFuncs['UTF-8'];
        const code = window.qrcode(0, 'M');
        code.addData(url, 'Byte');
        code.make();
        qr.src = code.createDataURL(4, 16);
        qr.hidden = false;
      } catch (_) { status.textContent = '资源已就绪，链接较长时请使用复制或打开'; }
    }
  }

  function receiptIsValid(receipt) {
    return receipt?.status === 'succeeded' && receipt.deliveryId &&
      (receipt.replayUntil === undefined || receipt.replayUntil > Date.now() / 1000);
  }

  function updateDeliveryActions() {
    const pending = operation?.status === 'pending';
    const recent = receiptIsValid(operation);
    if (recentDelivery) {
      recentDelivery.hidden = !pending && !recent;
      recentDelivery.disabled = running && viewing !== operation;
      recentDelivery.textContent = pending ? '查看领取进度' : '查看上次领取';
    }
    for (const [id, button] of resultButtons) {
      const same = id === operation?.resultId;
      button.disabled = Boolean((pending || running) && !same);
      button.textContent = same && pending ? '查看进度' : receipts.has(id) || (same && operation.status === 'succeeded') ? '查看链接' : '获取资源';
    }
    if (renewDelivery) renewDelivery.hidden = running || pending || !finalResult || !receiptIsValid(viewing) || !items.some((item) =>
      item.result_id === viewing.resultId && item.expires_at > Date.now() / 1000);
  }

  async function resume() {
    if (!viewing || running) return;
    const receipt = viewing;
    running = true;
    updateDeliveryActions();
    retry.hidden = true;
    if (recoverySearch) recoverySearch.hidden = true;
    if (renewDelivery) renewDelivery.hidden = true;
    clearResult();
    byId('shopDeliveryResourceTitle').textContent = receipt.title;
    status.textContent = '正在获取资源...';
    const started = Date.now();
    try {
      await ensureSession();
      if (!receipt.deliveryId && (receipt !== operation || receipt.status !== 'pending')) throw new Error('领取记录无效');
      let data = receipt.deliveryId
        ? await api(`/shop-api/v1/deliveries/${encodeURIComponent(receipt.deliveryId)}`)
        : await api('/shop-api/v1/deliveries', { method: 'POST', headers: { 'Idempotency-Key': receipt.key },
          body: JSON.stringify({ result_id: receipt.resultId, action: 'receive' }) });
      if (!data.delivery_id || (receipt.deliveryId && data.delivery_id !== receipt.deliveryId)) throw new Error('领取记录不匹配');
      receipt.deliveryId = data.delivery_id;
      if (receipt === operation) store();
      let consecutive = 0;
      while (data.status === 'pending' || data.status === 'reconciliation') {
        status.textContent = data.status === 'reconciliation' ? '正在核对远端结果，请稍后...' : '正在生成链接，请稍候...';
        if (Date.now() - started > 15 * 60 * 1000) throw new Error('领取仍在处理中，请稍后重试恢复');
        const previousStatus = data.status;
        const baseDelay = Math.max(1500, data.poll_after_ms || 1500);
        await sleep(Math.min(15000, baseDelay * 1.5 ** consecutive) + Math.floor(Math.random() * 350));
        data = await api(`/shop-api/v1/deliveries/${encodeURIComponent(receipt.deliveryId)}`);
        if (data.delivery_id !== receipt.deliveryId) throw new Error('领取记录不匹配');
        consecutive = data.status === previousStatus ? Math.min(consecutive + 1, 6) : 0;
      }
      if (data.status === 'failed') {
        receipt.status = 'failed';
        if (receipt === operation) store();
        status.textContent = '资源暂不可用，可以重新搜索其他来源';
        if (recoverySearch) recoverySearch.hidden = false;
      } else if (data.status === 'succeeded') displayResult(data);
      else throw new Error('领取状态无效，请稍后重试');
    } catch (error) {
      const terminal = ['RESULT_EXPIRED', 'DELIVERY_EXPIRED', 'RESULT_NOT_FOUND', 'NOT_FOUND', 'VISITOR_EXPIRED', 'INVALID_TOKEN'].includes(error.code);
      status.textContent = terminal ? '原领取或搜索结果已失效，请重新搜索' :
        error.name === 'TypeError' ? '连接中断，请重试恢复原领取' : error.message || '网络异常，请重试恢复原领取';
      retry.hidden = terminal;
      if (terminal) {
        receipt.status = 'failed';
        if (receipt === operation) store();
        if (recoverySearch) recoverySearch.hidden = false;
      }
    } finally {
      running = false;
      updateDeliveryActions();
    }
  }

  function openReceipt(receipt = operation) {
    if (!receipt || (running && receipt !== viewing)) return;
    if (receipt !== viewing) clearResult();
    viewing = receipt;
    if (!dialog.open) dialog.showModal();
    if (receipt.status === 'failed' || (receipt.status === 'succeeded' && !receiptIsValid(receipt))) {
      byId('shopDeliveryResourceTitle').textContent = receipt.title;
      stillValid();
    } else if (receiptIsValid(receipt) && finalResult) displayResult(finalResult);
    else void resume();
  }

  function receive(item, startNew = false) {
    if (running || operation?.status === 'pending') {
      if (item.result_id === operation.resultId) openReceipt();
      return;
    }
    const existing = receipts.get(item.result_id) ||
      (operation?.status === 'succeeded' && item.result_id === operation.resultId ? operation : null);
    if (!startNew && existing) {
      openReceipt(existing);
      return;
    }
    const key = crypto.randomUUID?.().replaceAll('-', '') ||
      Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('');
    clearResult();
    operation = { key, resultId: item.result_id,
      title: item.title, createdAt: Date.now(), status: 'pending' };
    store();
    updateDeliveryActions();
    openReceipt();
  }

  function updateSearchActions() {
    if (stopSearch) stopSearch.hidden = !searchInProgress;
    if (retrySearch) retrySearch.hidden = !searchFeedback || searchInProgress;
  }

  function render() {
    results.classList.add('shop-results');
    results.replaceChildren();
    resultButtons.clear();
    const visible = items.filter((item) => !selectedCloud || item.cloud_name === selectedCloud);
    summary.textContent = searchFeedback
      ? (visible.length ? `已显示 ${visible.length} 条资源；` : '') + searchFeedback
      : `找到 ${visible.length} 条资源` + (searchInProgress ? '，继续搜索中...' : '');
    const classicFilters = byId('netdisk-filter-bar');
    if (classicFilters) {
      classicFilters.classList.remove('hidden');
      classicFilters.replaceChildren();
      for (const cloud of ['', ...new Set(items.map((item) => item.cloud_name))]) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'filter-btn' + (selectedCloud === cloud ? ' active' : '');
        button.textContent = (cloud || '全部') + ' ' + String(cloud ? items.filter((item) => item.cloud_name === cloud).length : items.length);
        button.addEventListener('click', () => { selectedCloud = cloud; render(); });
        classicFilters.append(button);
      }
    }
    if (!visible.length) {
      const empty = document.createElement('p');
      empty.textContent = items.length ? '该网盘暂无结果' : (searchInProgress ? '正在搜索...' : '暂无搜索结果');
      if (!items.length && !searchInProgress && !searchFeedback && searchedQuery && byId('shopRequestForm')) {
        const suggest = document.createElement('button');
        suggest.type = 'button';
        suggest.className = 'shop-secondary-action';
        suggest.textContent = '用此关键词求片';
        suggest.addEventListener('click', () => openRequest(searchedQuery));
        empty.className = 'shop-empty-action';
        empty.append(suggest);
      }
      results.append(empty);
    }
    for (const item of visible) {
      const row = document.createElement('article');
      row.className = 'shop-result';
      const icon = document.createElement('img');
      icon.src = '/themes/cinema/assets/icons/' + ({ '夸克网盘': 'quark', '百度网盘': 'baidu', '阿里云盘': 'aliyun', 'UC网盘': 'uc',
        '迅雷网盘': 'xunlei', '光鸭云盘': 'guangya', '悟空网盘': 'wukong', '移动云盘': 'mobile', '磁力链接': 'magnet',
        '迅雷链接': 'xunlei', '电驴链接': 'ed2k' }[item.cloud_name] || 'all') + '.webp';
      icon.alt = '';
      const info = document.createElement('div');
      const title = document.createElement('h3');
      title.textContent = item.title;
      const cloud = document.createElement('p');
      cloud.textContent = item.cloud_name;
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = '获取资源';
      button.addEventListener('click', () => receive(item));
      resultButtons.set(item.result_id, button);
      info.append(title, cloud);
      row.append(icon, info, button);
      results.append(row);
    }
    document.querySelectorAll('[data-drive-count]').forEach((node) => {
      node.textContent = String(node.dataset.driveCount === 'all' ? items.length : items.filter((item) => item.cloud_name === node.dataset.driveCount).length);
    });
    updateSearchActions();
    updateDeliveryActions();
  }

  async function search() {
    const query = input.value.trim();
    const sequence = ++searchSequence;
    if (searchController) searchController.abort();
    searchInProgress = false;
    searchFeedback = '';
    byId('searchShell')?.classList.remove('hidden');
    document.querySelector('.filter-and-count-container')?.classList.remove('hidden');
    const characters = [...query].length;
    if (characters < 2 || characters > 80) {
      summary.textContent = '请输入 2 至 80 个字符的搜索词';
      updateSearchActions();
      return;
    }
    if (typeof location !== 'undefined' && typeof history !== 'undefined') {
      const url = new URL(location.href);
      url.searchParams.delete('keyword');
      url.searchParams.delete('kw');
      url.searchParams.set('q', query);
      try { history.replaceState(history.state, '', url); } catch (_) { /* The current search still works. */ }
    }
    const controller = new AbortController();
    searchController = controller;
    searchedQuery = query;
    receipts.clear();
    items = [];
    selectedCloud = '';
    searchInProgress = true;
    document.querySelectorAll('.source-chip').forEach((node) => node.classList.toggle('is-active', !node.dataset.drive));
    results.replaceChildren();
    resultButtons.clear();
    summary.textContent = '正在搜索...';
    updateSearchActions();
    if (byId('searchQueryHeading')) byId('searchQueryHeading').textContent = query;
    try {
      await ensureSession();
      if (sequence !== searchSequence) return;
      await searchUpdates(query, controller.signal, (batch) => {
        if (sequence !== searchSequence) return;
        items.push(...batch);
        render();
      });
      if (sequence !== searchSequence) return;
      searchInProgress = false;
      render();
    } catch (error) {
      if (sequence === searchSequence) {
        searchInProgress = false;
        if (error.code === 'VISITOR_EXPIRED' || error.sessionUncertain) csrf = '';
        searchFeedback = error.name === 'TypeError' ? '连接中断，请重新搜索' : error.message || '搜索失败，请稍后重试';
        render();
      }
    }
  }

  byId('shopDeliveryClose').addEventListener('click', () => dialog.close());
  dialog.addEventListener('click', (event) => { if (event.target === dialog && event.clientX < dialog.getBoundingClientRect().left) dialog.close(); });
  retry.addEventListener('click', resume);
  stopSearch?.addEventListener('click', () => {
    ++searchSequence;
    searchController?.abort();
    searchInProgress = false;
    searchFeedback = '已停止搜索';
    render();
  });
  retrySearch?.addEventListener('click', search);
  recentDelivery?.addEventListener('click', () => openReceipt());
  renewDelivery?.addEventListener('click', () => {
    const item = items.find((item) => item.result_id === viewing?.resultId);
    if (item && item.expires_at > Date.now() / 1000 && receiptIsValid(viewing)) receive(item, true);
    else {
      renewDelivery.hidden = true;
      status.textContent = '搜索结果已过期，请重新搜索后再领取';
      if (recoverySearch) recoverySearch.hidden = false;
    }
  });
  recoverySearch?.addEventListener('click', () => {
    dialog.close();
    if (input.value.trim()) void search();
    else input.focus();
  });
  function stillValid() {
    if (!finalResult || Date.now() / 1000 >= finalResult.replay_until) {
      status.textContent = '领取结果已过期，请重新搜索领取';
      clearResult();
      retry.hidden = true;
      updateDeliveryActions();
      if (recoverySearch) recoverySearch.hidden = false;
      return false;
    }
    return true;
  }
  byId('shopDeliveryCopy').addEventListener('click', async () => {
    if (!stillValid()) return;
    const selected = finalResult;
    try { await navigator.clipboard.writeText(link.value); if (selected === finalResult) status.textContent = '链接已复制'; }
    catch (_) { if (selected === finalResult) { link.focus(); link.select(); status.textContent = '请复制已选中的链接'; } }
  });
  open.addEventListener('click', (event) => { if (!stillValid()) event.preventDefault(); });
  byId('resultsSearchForm')?.addEventListener('submit', (event) => { event.preventDefault(); search(); });
  byId('searchButton')?.addEventListener('click', search);
  if (byId('searchInput')) input.addEventListener('keydown', (event) => { if (event.key === 'Enter') { event.preventDefault(); search(); } });
  document.querySelectorAll('.source-chip').forEach((node) => node.addEventListener('click', () => {
    selectedCloud = node.dataset.drive || '';
    document.querySelectorAll('.source-chip').forEach((other) => other.classList.toggle('is-active', other === node));
    render();
  }));
  document.querySelectorAll('.hot-word-item').forEach((node) => node.addEventListener('click', () => { input.value = node.dataset.keyword; search(); }));
  if (byId('hotSearchList')) for (const word of (window.HOT_SEARCH_WORDS || []).slice(0, 10)) {
    const anchor = document.createElement('a');
    anchor.href = '/search?q=' + encodeURIComponent(word);
    anchor.textContent = word;
    byId('hotSearchList').append(anchor);
  }
  byId('themeToggle')?.addEventListener('click', () => {
    const dark = document.documentElement.dataset.theme !== 'dark';
    document.documentElement.dataset.theme = dark ? 'dark' : 'light';
    byId('themeToggle').setAttribute('aria-pressed', String(dark));
  });
  const historyDialog = byId('shopHistoryDialog');
  const historyList = byId('shopHistoryList');
  const historyStatus = byId('shopHistoryStatus');
  const historyRefresh = byId('shopHistoryRefresh');
  let historyType = 'deliveries';
  let historyRequest;

  function historyRow(record, requests) {
    const row = document.createElement('li');
    const info = document.createElement('div');
    const title = document.createElement('strong');
    const detail = document.createElement('span');
    const action = document.createElement('button');
    action.type = 'button';
    info.append(title, detail);
    row.append(info);
    if (requests) {
      title.textContent = record.resource_name;
      const label = {pending: '待处理', completed: '已满足', ignored: '暂未收录'}[record.status];
      const updated = new Date(record.updated_at.replace(' ', 'T') + 'Z');
      detail.textContent = [label, Number.isNaN(updated.getTime()) ? '' : updated.toLocaleString()].filter(Boolean).join(' · ');
      if (record.status === 'completed') {
        const length = [...record.resource_name].length;
        const direct = length >= 2 && length <= 80;
        action.textContent = direct ? '搜索资源' : '编辑关键词';
        action.addEventListener('click', () => {
          historyDialog.close();
          input.value = record.resource_name;
          if (direct) void search();
          else { input.focus(); input.select(); }
        });
        row.append(action);
      }
    } else {
      title.textContent = record.title;
      const ready = record.status === 'succeeded';
      const state = {pending: '生成中', reconciliation: '核对中', failed: '领取失败'}[record.status];
      const label = ready ? '可回看到 ' + new Date(record.replay_until * 1000).toLocaleTimeString() : state;
      detail.textContent = [record.cloud_name, label].join(' · ');
      if (ready) {
        action.textContent = '查看链接';
        action.addEventListener('click', () => {
          if (running && viewing.deliveryId !== record.delivery_id) {
            historyStatus.textContent = '正在获取另一份资源，请稍后再查看';
            return;
          }
          historyDialog.close();
          const known = operation?.deliveryId === record.delivery_id ? operation :
            [...receipts.values()].find(receipt => receipt.deliveryId === record.delivery_id);
          openReceipt(known || {deliveryId: record.delivery_id, title: record.title,
            status: 'succeeded', replayUntil: record.replay_until});
        });
        row.append(action);
      }
    }
    return row;
  }

  async function showHistory(type) {
    historyRequest?.abort();
    const controller = new AbortController();
    historyRequest = controller;
    historyType = type;
    const requests = type === 'requests';
    byId('shopHistoryDeliveries').setAttribute('aria-pressed', String(!requests));
    byId('shopHistoryRequests')?.setAttribute('aria-pressed', String(requests));
    byId('shopHistoryHint').textContent = requests ? '仅显示本店当前访客会话最近 20 条求片。' :
      '仅显示本店当前访客会话最近 20 条未过期记录。领取成功后 5 分钟内可回看。';
    historyList.replaceChildren();
    historyRefresh.disabled = true;
    historyRefresh.textContent = '刷新';
    historyStatus.textContent = '正在加载…';
    if (!historyDialog.open) historyDialog.showModal();
    try {
      await ensureSession();
      if (controller.signal.aborted) return;
      const data = await api('/shop-api/v1/' + type, {signal: controller.signal});
      if (controller.signal.aborted) return;
      const rows = data.items.map(record => historyRow(record, requests));
      historyList.replaceChildren(...rows);
      historyStatus.textContent = rows.length ? '' : requests ? '暂无求片记录' : '暂无可回看的领取记录';
    } catch (error) {
      if (controller.signal.aborted) return;
      historyStatus.textContent = error.code ? error.message : '记录暂时无法加载，请重试';
      historyRefresh.textContent = '重试';
    } finally {
      if (!controller.signal.aborted) historyRefresh.disabled = false;
    }
  }
  byId('shopHistoryOpen')?.addEventListener('click', () => showHistory(historyType));
  byId('shopHistoryClose')?.addEventListener('click', () => historyDialog.close());
  historyDialog?.addEventListener('close', () => {
    if (historyDialog.open) return;
    historyRequest?.abort();
    historyList.replaceChildren();
  });
  byId('shopHistoryDeliveries')?.addEventListener('click', () => showHistory('deliveries'));
  byId('shopHistoryRequests')?.addEventListener('click', () => showHistory('requests'));
  historyRefresh?.addEventListener('click', () => showHistory(historyType));

  const requestForm = byId('shopRequestForm');
  let requestEdited = false;
  function openRequest(keyword) {
    if (!requestEdited) {
      requestForm.elements.resource_name.value = keyword;
      byId('shopRequestStatus').textContent = '';
      byId('shopRequestProgress').hidden = true;
    }
    byId('shopRequestDialog').showModal();
  }
  if (requestForm) {
    const requestDialog = byId('shopRequestDialog');
    const requestStatus = byId('shopRequestStatus');
    const submit = requestForm.querySelector('[type=submit]');
    const progress = byId('shopRequestProgress');
    let previousRequest;
    byId('shopRequestOpen').addEventListener('click', () => openRequest(input.value.trim()));
    requestForm.addEventListener('input', () => {
      requestEdited = true;
      requestStatus.textContent = '';
      progress.hidden = true;
    });
    progress.addEventListener('click', () => {
      requestDialog.close();
      void showHistory('requests');
    });
    byId('shopRequestClose').addEventListener('click', () => requestDialog.close());
    requestForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (submit.disabled) return;
      const fields = Object.fromEntries(new FormData(requestForm));
      const body = JSON.stringify(fields);
      if (previousRequest?.body !== body) {
        const key = Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('');
        previousRequest = {body, key};
      }
      submit.disabled = true;
      requestEdited = true;
      progress.hidden = true;
      for (const field of requestForm.querySelectorAll('input,textarea')) field.readOnly = true;
      requestStatus.textContent = '正在提交…';
      try {
        await ensureSession();
        await api('/shop-api/v1/requests', {method: 'POST', body, headers: {'Idempotency-Key': previousRequest.key}});
        requestForm.reset();
        requestEdited = false;
        previousRequest = null;
        requestStatus.textContent = '需求已提交。可在「我的记录」查看处理进度。';
        progress.hidden = false;
      } catch (error) {
        requestStatus.textContent = error.code ? error.message : '提交未确认，可先查看求片进度，或原样重试。';
        progress.hidden = false;
      } finally {
        for (const field of requestForm.querySelectorAll('input,textarea')) field.readOnly = false;
        submit.disabled = false;
      }
    });
  }
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey) || 'null');
    if (saved && ['pending', 'succeeded'].includes(saved.status) && /^[a-f0-9]{64}$/.test(saved.resultId)
        && typeof saved.key === 'string' && typeof saved.title === 'string') operation = saved;
  } catch (_) { /* Ignore invalid or disabled local storage. */ }
  updateDeliveryActions();
  ensureSession().then(() => {
    if (operation?.status === 'pending' && !running && !dialog.open) openReceipt();
    // Restore only an untouched initial query; explicit user actions own startup.
    if (searchSequence === 0) {
      if (initialQuery && input.value.trim() === initialQuery) search();
      else summary.textContent = '搜索网盘资源';
    }
  }).catch(() => {
    if (searchSequence !== 0) return;
    searchFeedback = '连接店铺失败，请重新搜索或重试领取';
    render();
  });
})();
