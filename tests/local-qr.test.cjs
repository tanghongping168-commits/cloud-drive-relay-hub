const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const vm = require('node:vm');
const qrcode = require('../static/vendor/qrcode-generator/qrcode.js');
const source = readFileSync(require.resolve('../static/js/local_qr.js'), 'utf8');

function helper(factory = qrcode) {
    const window = {qrcode: factory};
    vm.runInNewContext(source, {window});
    return window.PanLocalQr;
}

for (const text of ['https://pan.quark.cn/s/local?pwd=abcd', 'https://example.test/资源?名称=测试😀']) {
    test('local QR exactly matches upstream UTF-8 bitmap: ' + text, () => {
        const previous = qrcode.stringToBytes;
        const actual = helper().toDataURL(text, 240);
        assert.equal(qrcode.stringToBytes, previous);
        let expected;
        try {
            qrcode.stringToBytes = qrcode.stringToBytesFuncs['UTF-8'];
            const code = qrcode(0, 'M');
            code.addData(text, 'Byte');
            code.make();
            const cell = Math.max(1, Math.floor(240 / (code.getModuleCount() + 8)));
            expected = code.createDataURL(cell, cell * 4);
        } finally {
            qrcode.stringToBytes = previous;
        }
        assert.equal(actual, expected);
        const gif = Buffer.from(actual.split(',')[1], 'base64');
        assert.equal(gif.subarray(0, 6).toString(), 'GIF87a');
        assert.ok(gif.readUInt16LE(6) > 100 && gif.readUInt16LE(6) <= 240);
        assert.equal(gif.readUInt16LE(6), gif.readUInt16LE(8));
    });
}

test('missing local QR library fails without any network fallback', () => {
    assert.throws(() => helper(null).toDataURL('https://example.test'), /unavailable/);
    assert.doesNotMatch(source, /fetch\(|XMLHttpRequest|https?:\/\//);
});

test('invalid and excessive UTF-8 data is rejected before QR work', () => {
    const api = helper();
    for (const text of ['', null, {}, 'a'.repeat(2049), '中'.repeat(683), '😀'.repeat(513)]) {
        assert.throws(() => api.toDataURL(text), /input/i);
    }
    for (const size of [null, true, 0, 99, 513, 240.5, '240']) {
        assert.throws(() => api.toDataURL('https://example.test', size), /input/i);
    }
});

test('maximum accepted byte length and every supported display size generate locally', () => {
    for (const size of [100, 180, 240, 512]) {
        assert.match(helper().toDataURL('x'.repeat(2048), size), /^data:image\/gif;base64,/);
    }
});

test('upstream encoder is restored even when QR generation throws', () => {
    function broken() { return {addData() { throw new Error('QR failure'); }}; }
    const previous = () => [];
    broken.stringToBytes = previous;
    broken.stringToBytesFuncs = {'UTF-8': (text) => Array.from(Buffer.from(text))};
    assert.throws(() => helper(broken).toDataURL('https://example.test'), /QR failure/);
    assert.equal(broken.stringToBytes, previous);
});
