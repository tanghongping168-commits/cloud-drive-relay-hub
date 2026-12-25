const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const vm = require('node:vm');

const source = readFileSync(require.resolve('../static/js/delivery_client.js'), 'utf8');
const tick = () => new Promise(setImmediate);
const item = (id = 'a', title = 'test') => ({result_id: id.repeat(64), title, cloud_name: 'cloud', expires_at: 2000000000});

function harness({nativeStream = true, stream = true, storageFails = false, initialQuery = '', bootstrapGate,
  failBootstrapOnce = false, stored = null} = {}) {
  const elements = new Map(), requests = [], streams = [], responses = [], timers = new Map();
  let serial = 0, requestKeys = 0;
  function element() {
    const classes = new Set();
    return {children: [], listeners: new Map(), hidden: false, open: false, value: '', textContent: '', dataset: {},
      classList: {add: name => classes.add(name), remove: name => classes.delete(name), toggle(name, value) { if (value) classes.add(name); else classes.delete(name); }},
      addEventListener(type, fn) { this.listeners.set(type, fn); },
      replaceChildren(...children) { this.children = children; }, append(...children) { this.children.push(...children); },
      removeAttribute(name) { delete this[name]; }, setAttribute(name, value) { this[name] = value; },
      showModal() { this.open = true; }, close() { this.open = false; }, focus() {}, select() {}
    };
  }
  for (const id of ['searchInput', 'resultContainer', 'resultCountText', 'searchButton', 'shopDeliveryDialog', 'shopDeliveryStatus',
    'shopDeliveryResult', 'shopDeliveryRetry', 'shopDeliveryUrl', 'shopDeliveryOpen', 'shopDeliveryQr', 'shopDeliveryResourceTitle',
    'shopDeliveryClose', 'shopDeliveryCopy', 'shopRecentDelivery', 'shopDeliveryRenew', 'shopDeliverySearch',
    'shopSearchStop', 'shopSearchRetry', 'shopHistoryOpen', 'shopHistoryClose', 'shopHistoryDeliveries', 'shopHistoryRequests',
    'shopHistoryRefresh', 'shopHistoryDialog', 'shopHistoryList', 'shopHistoryStatus', 'shopHistoryHint']) elements.set(id, element());
  elements.get('searchInput').value = initialQuery;
  const chips = [element(), element()];
  chips[1].dataset.drive = 'other';
  class EventSource {
    constructor(url) { this.url = url; this.closed = false; streams.push(this); }
    close() { this.closed = true; }
    message(data) { this.onmessage?.({data: typeof data === 'string' ? data : JSON.stringify(data)}); }
    error() { this.onerror?.(); }
  }
  vm.runInNewContext(source, {
    document: {body: element(), getElementById: id => elements.get(id) || null, createElement: element,
      querySelector: () => null, querySelectorAll: selector => selector === '.source-chip' ? chips : []},
    window: {EventSource: nativeStream ? EventSource : undefined, matchMedia: () => ({matches: false})},
    AbortController, URL, crypto: {randomUUID: () => 'key-for-stable-receive-' + ++requestKeys},
    navigator: {clipboard: {writeText: async () => {}}},
    sessionStorage: {getItem() { if (storageFails) throw Error('blocked'); return stored && JSON.stringify(stored); }, setItem() { if (storageFails) throw Error('blocked'); }, removeItem() {}},
    setTimeout(fn, ms) { const id = ++serial; timers.set(id, {fn, ms}); return id; },
    clearTimeout(id) { timers.delete(id); },
    async fetch(path, options) {
      requests.push({path, options});
      if (path.endsWith('/session')) return {ok: true, json: async () => ({success: true, data: {csrf_token: 'c'.repeat(64)}})};
      if (path.endsWith('/bootstrap')) {
        if (bootstrapGate) await bootstrapGate.promise;
        if (failBootstrapOnce) {
          failBootstrapOnce = false;
          return {ok: false, json: async () => ({success: false})};
        }
        return {ok: true, json: async () => ({success: true, data: {pc_qr_code: true, search: {stream}}})};
      }
      assert.ok(responses.length, 'unexpected request: ' + path);
      const data = responses.shift();
      if (data instanceof Error) throw data;
      return {ok: true, json: async () => ({success: true, data})};
    }
  });
  return {elements, requests, streams, responses, timers, chips,
    async search(query = 'test') {
      elements.get('searchInput').value = query;
      const done = elements.get('searchButton').listeners.get('click')();
      await tick();
      return {done};
    },
    summary: () => elements.get('resultCountText').textContent,
    rows: () => elements.get('resultContainer').children,
    titles() { return this.rows().filter(row => row.children.length === 3).map(row => row.children[1].children[0].textContent); }
  };
}

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return {promise, resolve};
}

test('typing before bootstrap does not start an unsubmitted query or spend a second search', async () => {
  const gate = deferred(), h = harness({bootstrapGate: gate});
  h.elements.get('searchInput').value = 'new query';
  gate.resolve(); await tick();
  assert.equal(h.streams.length, 0);
  assert.equal(h.requests.length, 2);
  const {done} = await h.search('new query');
  assert.equal(h.streams.length, 1);
  h.streams[0].message({type: 'start'}); h.streams[0].message({type: 'complete', count: 0}); await done;
});

test('a manual query submitted during bootstrap is not superseded by automatic initialization', async () => {
  const gate = deferred(), h = harness({bootstrapGate: gate, initialQuery: 'from URL'});
  const {done} = await h.search('manual query');
  let finished = false; done.then(() => { finished = true; });
  gate.resolve(); await tick();
  assert.equal(finished, false);
  assert.equal(h.streams.length, 1);
  assert.match(h.streams[0].url, /q=manual%20query$/);
  h.streams[0].message({type: 'start'}); h.streams[0].message({type: 'complete', count: 0}); await done;
});

test('an untouched URL query still starts exactly once after bootstrap', async () => {
  const gate = deferred(), h = harness({bootstrapGate: gate, initialQuery: 'from URL'});
  assert.equal(h.streams.length, 0);
  gate.resolve(); await tick();
  assert.equal(h.streams.length, 1);
  assert.match(h.streams[0].url, /q=from%20URL$/);
  h.streams[0].message({type: 'start'}); h.streams[0].message({type: 'complete', count: 0}); await tick();
  assert.equal(h.timers.size, 0);
});

test('editing an initial URL query before bootstrap does not silently submit the edit', async () => {
  const gate = deferred(), h = harness({bootstrapGate: gate, initialQuery: 'from URL'});
  h.elements.get('searchInput').value = 'unfinished edit';
  gate.resolve(); await tick();
  assert.equal(h.streams.length, 0);
  assert.equal(h.requests.length, 2);
});

test('bootstrap does not erase validation from an explicit empty search', async () => {
  const gate = deferred(), h = harness({bootstrapGate: gate});
  const {done} = await h.search(''); await done;
  assert.match(h.summary(), /2 至 80/);
  gate.resolve(); await tick();
  assert.match(h.summary(), /2 至 80/);
  assert.equal(h.streams.length, 0);
});

test('pre-bootstrap typing cannot create an extra JSON fallback request', async () => {
  const gate = deferred(), h = harness({bootstrapGate: gate, nativeStream: false});
  h.elements.get('searchInput').value = 'new query';
  gate.resolve(); await tick();
  assert.equal(h.requests.length, 2);
  h.responses.push({items: [item()]});
  const {done} = await h.search('new query'); await done;
  assert.equal(h.requests.length, 3);
  assert.deepEqual(h.titles(), ['test']);
});

test('native stream renders each batch before completion without issuing a sync search', async () => {
  const h = harness(); await tick();
  const {done} = await h.search();
  assert.match(h.streams[0].url, /\/search\/stream\?q=test$/);
  h.streams[0].message({type: 'start'});
  h.streams[0].message({type: 'update', items: [item()]});
  assert.deepEqual(h.titles(), ['test']);
  assert.match(h.summary(), /继续搜索/);
  h.streams[0].message({type: 'update', items: [item('b', 'second')]});
  h.streams[0].message({type: 'complete', count: 2}); await done;
  assert.deepEqual(h.titles(), ['test', 'second']);
  assert.equal(h.streams[0].closed, true);
  assert.equal(h.requests.length, 2);
  assert.equal(h.timers.size, 0);
});

test('stream network failure closes instead of reconnecting or falling back and retains partial tickets', async () => {
  const h = harness(); await tick(); const {done} = await h.search();
  h.streams[0].message({type: 'start'});
  h.streams[0].message({type: 'update', items: [item()]});
  h.streams[0].error(); await done;
  assert.equal(h.streams[0].closed, true);
  assert.deepEqual(h.titles(), ['test']);
  assert.match(h.summary(), /已显示 1 条资源/);
  assert.equal(h.requests.length, 2);
});

test('initialization failure retries on action and stopping keeps already discovered results', async () => {
  const h = harness({failBootstrapOnce: true, initialQuery: 'fixture'});
  await tick();
  assert.equal(h.elements.get('shopSearchRetry').hidden, false);
  assert.equal(h.streams.length, 0);
  const retry = h.elements.get('shopSearchRetry').listeners.get('click')();
  await tick();
  assert.equal(h.requests.filter(request => request.path.endsWith('/bootstrap')).length, 2);
  h.streams[0].message({type: 'start'});
  h.streams[0].message({type: 'update', items: [item()]});
  h.elements.get('shopSearchStop').listeners.get('click')();
  await retry;
  assert.equal(h.streams[0].closed, true);
  assert.deepEqual(h.titles(), ['test']);
  assert.match(h.summary(), /已停止搜索/);
});

test('previous receipt after reload is opened by GET and an expired view never starts a new claim', async () => {
  const receipt = {status: 'succeeded', deliveryId: 'a'.repeat(32), resultId: 'a'.repeat(64), key: 'previous-request-key',
    title: 'test', replayUntil: 2000000000};
  const h = harness({stored: receipt});
  await tick();
  h.responses.push({status: 'succeeded', delivery_id: receipt.deliveryId, url: 'https://pan.quark.cn/s/synthetic', replay_until: 2000000000});
  h.elements.get('shopRecentDelivery').listeners.get('click')();
  await tick();
  assert.match(h.requests.at(-1).path, /\/deliveries\/a{32}$/);
  assert.notEqual(h.requests.at(-1).options.method, 'POST');
  assert.match(h.elements.get('shopDeliveryStatus').textContent, /资源已就绪/);

  const expired = harness({stored: {...receipt, replayUntil: 1}});
  await tick();
  const {done} = await expired.search();
  expired.streams[0].message({type: 'start'});
  expired.streams[0].message({type: 'update', items: [item()]});
  expired.streams[0].message({type: 'complete', count: 1}); await done;
  const button = expired.rows()[0].children[2];
  assert.equal(button.textContent, '查看链接');
  button.listeners.get('click')(); await tick();
  assert.equal(expired.requests.length, 2);
  assert.match(expired.elements.get('shopDeliveryStatus').textContent, /已过期/);
});

test('a completed result opens in place and an explicit new claim sends a fresh POST', async () => {
  const h = harness();
  await tick();
  const {done} = await h.search();
  h.streams[0].message({type: 'start'});
  h.streams[0].message({type: 'update', items: [item()]});
  h.streams[0].message({type: 'complete', count: 1}); await done;
  const rowAction = h.rows()[0].children[2];
  const result = {status: 'succeeded', url: 'https://pan.quark.cn/s/synthetic', replay_until: 2000000000};
  h.responses.push({...result, delivery_id: 'first'});
  rowAction.listeners.get('click')(); await tick();
  assert.equal(rowAction.textContent, '查看链接');
  rowAction.listeners.get('click')(); await tick();
  h.responses.push({...result, delivery_id: 'second'});
  h.elements.get('shopDeliveryRenew').listeners.get('click')(); await tick();
  const deliveries = h.requests.filter(request => request.path.endsWith('/deliveries'));
  assert.equal(deliveries.length, 2);
  assert.ok(deliveries.every(request => request.options.method === 'POST'));
  assert.notEqual(deliveries[0].options.headers['Idempotency-Key'], deliveries[1].options.headers['Idempotency-Key']);
});

test('alternating between two results never POSTs again and preserves the latest receipt', async () => {
  const h = harness({storageFails: true});
  await tick();
  const {done} = await h.search();
  h.streams[0].message({type: 'start'});
  h.streams[0].message({type: 'update', items: [item('a', 'A'), item('b', 'B')]});
  h.streams[0].message({type: 'complete', count: 2}); await done;
  const click = async (index, id) => {
    h.responses.push({status: 'succeeded', url: 'https://pan.quark.cn/s/' + id, replay_until: 2000000000, delivery_id: id});
    h.rows()[index].children[2].listeners.get('click')();
    await tick();
    assert.equal(h.elements.get('shopDeliveryUrl').value, 'https://pan.quark.cn/s/' + id);
    h.elements.get('shopDeliveryClose').listeners.get('click')();
  };
  await click(0, 'first');
  await click(1, 'second');
  assert.ok(h.rows().every(row => row.children[2].textContent === '查看链接'));
  await click(0, 'first');
  assert.equal(h.requests.at(-1).path, '/shop-api/v1/deliveries/first');
  h.responses.push({status: 'succeeded', url: 'https://pan.quark.cn/s/second', replay_until: 2000000000, delivery_id: 'second'});
  h.elements.get('shopRecentDelivery').listeners.get('click')();
  await tick();
  assert.equal(h.requests.at(-1).path, '/shop-api/v1/deliveries/second');
  assert.equal(h.requests.filter(r => r.options.method === 'POST' && r.path.endsWith('/deliveries')).length, 2);
});

test('history works without browser storage and only GETs a known receipt even after a network retry', async () => {
  const h = harness({storageFails: true});
  await tick();
  const receipt = {delivery_id: 'd'.repeat(32), title: 'test', status: 'succeeded', cloud_name: 'cloud', replay_until: 2000000000};
  h.responses.push({items: [receipt]}, new TypeError('network'));
  await h.elements.get('shopHistoryOpen').listeners.get('click')();
  const action = h.elements.get('shopHistoryList').children[0].children[1];
  action.listeners.get('click')();
  await tick();
  assert.equal(h.elements.get('shopDeliveryRetry').hidden, false);
  h.responses.push({...receipt, url: 'https://pan.quark.cn/s/test'});
  await h.elements.get('shopDeliveryRetry').listeners.get('click')();
  assert.equal(h.elements.get('shopDeliveryRenew').hidden, true);
  assert.equal(h.elements.get('shopDeliveryUrl').value, 'https://pan.quark.cn/s/test');
  assert.deepEqual(h.requests.slice(2).map(r => r.options.method ?? 'GET'), ['GET', 'GET', 'GET']);
});

test('past-due replay does not leave a URL, open action or QR code behind', async () => {
  const h = harness({nativeStream: false});
  await tick();
  h.responses.push({items: [item()]});
  const {done} = await h.search(); await done;
  h.responses.push({status: 'succeeded', delivery_id: 'expired', url: 'https://pan.quark.cn/s/test', replay_until: 1});
  h.rows()[0].children[2].listeners.get('click')();
  await tick();
  assert.equal(h.elements.get('shopDeliveryUrl').value, '');
  assert.equal(h.elements.get('shopDeliveryOpen').href, undefined);
  assert.equal(h.elements.get('shopDeliveryQr').src, undefined);
  assert.equal(h.elements.get('shopDeliveryRenew').hidden, true);
  assert.equal(h.elements.get('shopDeliverySearch').hidden, false);
});

test('request tab retains no contact or note and only a deliberate search starts discovery', async () => {
  const h = harness();
  await tick();
  h.responses.push({items: [{resource_name: '测试资源', status: 'completed', updated_at: '2026-12-12 12:00:00'}]});
  await h.elements.get('shopHistoryRequests').listeners.get('click')();
  assert.equal(h.streams.length, 0);
  const row = h.elements.get('shopHistoryList').children[0];
  assert.equal(row.children[0].children[0].textContent, '测试资源');
  assert.match(row.children[0].children[1].textContent, /已满足/);
  row.children[1].listeners.get('click')();
  await tick();
  assert.equal(h.streams.length, 1);
  assert.equal(h.elements.get('searchInput').value, '测试资源');
  h.streams[0].message({type: 'start'});
  h.streams[0].message({type: 'complete', count: 0}); await tick();
  assert.ok(!h.requests.some(r => r.path.endsWith('/deliveries')));
});

test('a new search cancels the old connection and ignores its late results', async () => {
  const h = harness(); await tick(); const first = await h.search();
  h.streams[0].message({type: 'start'});
  const second = await h.search('new query');
  await first.done;
  assert.equal(h.streams[0].closed, true);
  h.streams[0].message({type: 'update', items: [item('a', 'stale')]});
  h.streams[1].message({type: 'start'});
  h.streams[1].message({type: 'update', items: [item('b', 'current')]});
  h.streams[1].message({type: 'complete', count: 1}); await second.done;
  assert.deepEqual(h.titles(), ['current']);
  assert.equal(h.timers.size, 0);
});

test('invalid new input also cancels an older search without late UI overwrite', async () => {
  const h = harness(); await tick(); const first = await h.search();
  const second = await h.search('x'); await first.done; await second.done;
  h.streams[0].message({type: 'start'});
  h.streams[0].message({type: 'complete', count: 0});
  assert.equal(h.streams.length, 1);
  assert.match(h.summary(), /2 至 80/);
});

test('native stream absence or explicitly disabled capability uses the existing JSON API exactly once', async () => {
  for (const options of [{nativeStream: false}, {stream: false}]) {
    const h = harness(options); await tick(); h.responses.push({items: [item()]});
    const {done} = await h.search(); await done;
    assert.equal(h.streams.length, 0);
    assert.equal(h.requests.length, 3);
    assert.match(h.requests[2].path, /\/search\?q=test$/);
    assert.deepEqual(h.titles(), ['test']);
  }
});

test('malformed SSE, excess results and invalid terminal counts close safely', async () => {
  for (const invalid of ['broken JSON', {type: 'update', items: []}, {type: 'complete', count: 3},
    {type: 'update', items: [{...item(), result_id: 'https://raw-link.invalid'}]},
    {type: 'update', items: Array.from({length: 51}, () => item())}]) {
    const h = harness(); await tick(); const {done} = await h.search();
    if (typeof invalid !== 'object' || invalid.type !== 'update' || invalid.items.length) h.streams[0].message({type: 'start'});
    h.streams[0].message(invalid); await done;
    assert.equal(h.streams[0].closed, true);
    assert.equal(h.requests.length, 2);
    assert.equal(h.timers.size, 0);
  }
});

test('search deadline closes the SSE connection and releases timers', async () => {
  const h = harness(); await tick(); const {done} = await h.search();
  const timer = [...h.timers.values()].find(timer => timer.ms === 60000);
  timer.fn(); await done;
  assert.equal(h.streams[0].closed, true);
  assert.match(h.summary(), /搜索超时/);
  assert.equal(h.timers.size, 0);
});

test('safe text rendering handles markup and the full Python Unicode title limit', async () => {
  const h = harness(); await tick(); const {done} = await h.search();
  h.streams[0].message({type: 'start'});
  const title = String.fromCodePoint(0x1f600).repeat(1024);
  h.streams[0].message({type: 'update', items: [item('a', title), item('b', '<img src=x onerror=alert(1)>')]});
  h.streams[0].message({type: 'complete', count: 2}); await done;
  assert.deepEqual(h.titles(), [title, '<img src=x onerror=alert(1)>']);
});

test('a streamed result uses the original delivery receipt path even when storage is disabled', async () => {
  const h = harness({storageFails: true}); await tick(); const {done} = await h.search();
  h.streams[0].message({type: 'start'});
  h.streams[0].message({type: 'update', items: [item()]});
  h.streams[0].message({type: 'complete', count: 1}); await done;
  h.responses.push({delivery_id: 'receipt', status: 'succeeded', url: 'https://pan.quark.cn/s/mock', replay_until: 2000000000});
  h.rows()[0].children[2].listeners.get('click')(); await tick();
  assert.equal(h.elements.get('shopDeliveryDialog').open, true);
  assert.equal(h.elements.get('shopDeliveryUrl').value, 'https://pan.quark.cn/s/mock');
  assert.equal(h.requests.length, 3);
  assert.match(h.requests[2].path, /\/deliveries$/);
  assert.equal(JSON.parse(h.requests[2].options.body).result_id, item().result_id);
  await h.elements.get('shopDeliveryCopy').listeners.get('click')();
  h.elements.get('shopDeliveryClose').listeners.get('click')();
  assert.equal(h.requests.length, 3);
});

test('filter selection survives incoming batches and terminal server errors do not retry', async () => {
  const h = harness(); await tick(); const {done} = await h.search();
  h.streams[0].message({type: 'start'});
  h.chips[1].listeners.get('click')();
  h.streams[0].message({type: 'update', items: [item()]});
  assert.deepEqual(h.titles(), []);
  h.streams[0].message({type: 'error', code: 'SEARCH_FAILED', message: 'search unavailable'}); await done;
  assert.equal(h.streams[0].closed, true);
  assert.equal(h.requests.length, 2);
});
