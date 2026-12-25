const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const vm = require('node:vm');

const source = readFileSync(require.resolve('../static/js/agent_qr.js'), 'utf8');
const cloud = '\u5938\u514b\u7f51\u76d8';
const identity = 'a'.repeat(32);
const key = 'b'.repeat(32);
const csrf = 'c'.repeat(64);
const recordKey = 'agent-qr:' + csrf.slice(0, 16);

function state(status) {
    return {id: identity, status, cloud_name: cloud, account_name: 'test account',
        expires_at: Math.floor(Date.now() / 1000) + 120, poll_after_ms: 2500,
        ...(status === 'waiting' ? {qr_url: 'https://su.quark.cn/4_eMHBJ?token=anonymous-challenge'} : {}),
        ...(status === 'ready' ? {nickname: 'test user'} : {}),
        ...(status === 'completed' ? {account_id: 1} : {})};
}

function harness({getFails = false, setFails = false, removeFails = false, saved = null} = {}) {
    const elements = new Map(), handlers = new Map(), requests = [], responses = [], events = [];
    const savedValues = new Map(saved ? [[recordKey, JSON.stringify(saved)]] : []);
    const timeouts = new Map();
    let timer = 0;
    function element(name) {
        const id = 'account-qr-' + name;
        if (!elements.has(id)) elements.set(id, {
            hidden: false, disabled: false, checked: false, open: false, textContent: '',
            listeners: new Map(),
            addEventListener(type, handler) { this.listeners.set(type, handler); },
            removeAttribute(attribute) { delete this[attribute]; },
            showModal() { this.open = true; },
            close() { this.open = false; }
        });
        return elements.get(id);
    }
    const document = {
        getElementById(id) { return element(id.replace('account-qr-', '')); },
        addEventListener(type, handler) { handlers.set(type, handler); },
        dispatchEvent(event) { events.push(event.type); }
    };
    vm.runInNewContext(source, {
        document, sessionStorage: {
            getItem(name) { if (getFails) throw new Error('storage unavailable'); return savedValues.get(name) || null; },
            setItem(name, value) { if (setFails) throw new Error('storage unavailable'); savedValues.set(name, value); },
            removeItem(name) { if (removeFails) throw new Error('storage unavailable'); savedValues.delete(name); }
        },
        crypto: {randomUUID: () => key},
        AbortSignal: {timeout: () => undefined},
        CustomEvent: class { constructor(type) { this.type = type; } },
        setTimeout(fn) { const id = ++timer; timeouts.set(id, fn); return id; },
        clearTimeout(id) { timeouts.delete(id); },
        setInterval: () => ++timer, clearInterval() {},
        qrcode: () => ({addData() {}, make() {}, createDataURL: () => 'data:image/gif;base64,test'}),
        async fetch(path, options) {
            requests.push({path, data: JSON.parse(options.body), headers: options.headers});
            assert.ok(responses.length, 'unexpected HTTP request: ' + path);
            const response = responses.shift();
            if (response instanceof Error) throw response;
            return {ok: true, status: 200, json: async () => ({success: true, data: response})};
        }
    });
    return {element, requests, responses, events, savedValues,
        open: (platform = cloud) => handlers.get('agent:qr-open')({detail: {cloud_name: platform, account_name: 'test account', csrf}}),
        async click(name) {
            await element(name).listeners.get('click')();
            await new Promise(setImmediate);
        },
        async poll() {
            const [id, callback] = timeouts.entries().next().value;
            timeouts.delete(id);
            await callback();
        },
        async consent() {
            element('confirmed').checked = true;
            element('confirmed').listeners.get('change')();
            await this.click('commit');
        }
    };
}

test('UC renders its official QR and keeps Quark recovery metadata separate', async () => {
    const uc = 'UC网盘';
    const saved = {key, id: identity, data: {cloud_name: cloud, account_name: 'test account'}};
    const h = harness({saved});
    h.responses.push({...state('waiting'), cloud_name: uc, qr_url: 'https://su.uc.cn/1_n0ZCv?token=uc-challenge'});
    await h.open(uc);
    assert.equal(h.requests.length, 0);
    await h.click('start');
    assert.equal(h.element('image').hidden, false);
    assert.match(h.element('title').textContent, /^UC网盘/);
    assert.equal(h.requests[0].data.cloud_name, uc);
    assert.deepEqual(JSON.parse(h.savedValues.get(recordKey)), saved);
    const ucRecord = h.savedValues.get(recordKey + ':uc');
    assert.equal(JSON.parse(ucRecord).data.cloud_name, uc);
    assert.doesNotMatch(ucRecord, /uc-challenge/);
});

test('Aliyun uses its passport QR and its own recovery metadata', async () => {
    const aliyun = '阿里云盘';
    const h = harness();
    h.responses.push({...state('waiting'), cloud_name: aliyun,
        qr_url: 'https://passport.aliyundrive.com/qrcodeCheck.htm?lgToken=aliyun-challenge'});
    await h.open(aliyun);
    await h.click('start');
    assert.equal(h.element('image').hidden, false);
    assert.match(h.element('title').textContent, /^阿里云盘/);
    assert.equal(h.requests[0].data.cloud_name, aliyun);
    assert.equal(h.savedValues.has(recordKey), false);
    const saved = h.savedValues.get(recordKey + ':aliyun');
    assert.equal(JSON.parse(saved).data.cloud_name, aliyun);
    assert.doesNotMatch(saved, /aliyun-challenge/);
});

test('QR creation and binding work when session storage writes are blocked', async () => {
    const h = harness({setFails: true});
    h.responses.push(state('waiting'), state('ready'), state('completed'));
    await h.open(); await h.click('start');
    assert.equal(h.element('image').hidden, false);
    assert.equal(h.element('close').disabled, false);
    assert.equal(h.element('storage-warning').hidden, false);
    await h.poll(); await h.consent();
    assert.equal(h.element('dialog').open, false);
    assert.deepEqual(h.events, ['agent:qr-completed']);
    assert.equal(h.requests.length, 3);
});

test('storage removal failure cannot hide a successful account binding', async () => {
    const h = harness({removeFails: true});
    h.responses.push(state('waiting'), state('ready'), state('completed'));
    await h.open(); await h.click('start'); await h.poll(); await h.consent();
    assert.equal(h.element('dialog').open, false);
    assert.deepEqual(h.events, ['agent:qr-completed']);
    assert.equal(h.element('retry').hidden, true);
    await h.open();
    assert.equal(h.element('dialog').open, true);
    assert.equal(h.requests.length, 3);
    assert.equal(h.element('storage-warning').hidden, false);
});

test('unavailable storage read allows an in-memory authorization and clean cancellation', async () => {
    const h = harness({getFails: true});
    h.responses.push(state('waiting'), state('cancelled'));
    await h.open(); await h.click('start'); await h.click('close');
    assert.equal(h.element('dialog').open, false);
    assert.equal(h.requests.length, 2);
    assert.equal(h.savedValues.size, 0);
    assert.deepEqual(h.events, []);
});

test('an uncertain QR creation keeps the same key and cannot be abandoned silently', async () => {
    const h = harness();
    h.responses.push(new Error('connection lost'), state('waiting'));
    await h.open(); await h.click('start');
    assert.equal(h.element('close').disabled, true);
    assert.equal(h.element('retry').hidden, false);
    await h.click('retry');
    assert.equal(h.requests[0].headers['Idempotency-Key'], h.requests[1].headers['Idempotency-Key']);
    assert.equal(h.element('close').disabled, false);
});

test('binding response loss retries the same authorization without creating another one', async () => {
    const h = harness();
    h.responses.push(state('waiting'), state('ready'), new Error('response lost'), state('completed'));
    await h.open(); await h.click('start'); await h.poll(); await h.consent();
    assert.equal(h.element('close').disabled, true);
    await h.click('retry');
    assert.equal(h.requests[2].path, h.requests[3].path);
    assert.deepEqual(h.requests[2].data, {confirmed: true});
    assert.deepEqual(h.events, ['agent:qr-completed']);
});

test('a lost poll response can be cancelled without retrying remote authorization', async () => {
    const h = harness();
    h.responses.push(state('waiting'), new Error('poll response lost'), state('cancelled'));
    await h.open(); await h.click('start'); await h.poll();
    assert.equal(h.element('retry').hidden, false);
    assert.equal(h.element('close').disabled, false);
    await h.click('close');
    assert.equal(h.requests[2].path.endsWith('/cancel'), true);
    assert.equal(h.element('dialog').open, false);
    assert.deepEqual(h.events, []);
});

test('binding requires consent and a completed poll does not ask to bind again', async () => {
    const h = harness({saved: {key, id: identity, data: {cloud_name: cloud, account_name: 'test account'}}});
    h.responses.push(state('completed'));
    await h.open(); await h.click('commit');
    assert.equal(h.requests.length, 1);
    assert.equal(h.requests[0].path.endsWith('/poll'), true);
    assert.deepEqual(h.events, ['agent:qr-completed']);
});

test('ready authorization does not commit before the checkbox is selected', async () => {
    const h = harness();
    h.responses.push(state('waiting'), state('ready'));
    await h.open(); await h.click('start'); await h.poll(); await h.click('commit');
    assert.equal(h.requests.length, 2);
    assert.equal(h.element('commit').disabled, true);
});

test('refresh after an unknown creation resumes the original request key', async () => {
    const h = harness({saved: {key, data: {cloud_name: cloud, account_name: 'test account'}}});
    h.responses.push(state('waiting'));
    await h.open();
    assert.equal(h.requests[0].headers['Idempotency-Key'], key);
    assert.equal(h.requests.length, 1);
});

test('browser recovery metadata never stores provider challenge or nickname', async () => {
    const h = harness();
    h.responses.push(state('waiting'), state('ready'));
    await h.open(); await h.click('start'); await h.poll();
    const saved = JSON.parse(h.savedValues.get(recordKey));
    assert.deepEqual(Object.keys(saved).sort(), ['data', 'id', 'key']);
    assert.deepEqual(Object.keys(saved.data).sort(), ['account_name', 'cloud_name']);
    assert.equal(h.savedValues.get(recordKey).includes('anonymous-challenge'), false);
    assert.equal(h.savedValues.get(recordKey).includes('test user'), false);
});
