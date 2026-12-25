const {test} = require('node:test');
const assert = require('node:assert/strict');
const {parse, isValidLink} = require('../static/js/resource-import.js');
const cloud = link => link.includes('quark') ? '夸克网盘' : link.includes('115') ? '115网盘' : '其他';

test('plain links receive titles and preserve all rows', () => {
    const rows = parse('https://pan.quark.cn/s/one\nhttps://pan.quark.cn/s/two', cloud);
    assert.equal(rows.length, 2);
    assert.equal(rows[0].name, '未命名资源 1');
    assert.equal(rows[1].share_link, 'https://pan.quark.cn/s/two');
    assert.equal(rows[1].cloud_name, '夸克网盘');
});
test('pasted title and separate extraction password survive import', () => {
    const [row] = parse('QA 电影 https://pan.quark.cn/s/one 提取码: abcd', cloud);
    assert.equal(row.name, 'QA 电影');
    assert.equal(row.share_link, 'https://pan.quark.cn/s/one?pwd=abcd');
});
test('115 passwords use the provider parameter', () => {
    assert.equal(parse('https://115.com/s/one 提取码: abcd', cloud)[0].share_link, 'https://115.com/s/one?password=abcd');
});
test('existing URL passwords stay intact', () => {
    assert.equal(parse('https://pan.quark.cn/s/one?pwd=efgh 提取码: abcd', cloud)[0].share_link, 'https://pan.quark.cn/s/one?pwd=efgh');
});
test('structured retry data keeps title, password and remarks', () => {
    const rows = parse('标题: QA 一\n链接: https://pan.quark.cn/s/one?pwd=abcd\n类型: 电影\n备注: 第一行\n第二行\n\n标题: QA 二\n链接: https://example.com/two', cloud);
    assert.equal(rows.length, 2);
    assert.equal(rows[0].type, '电影');
    assert.equal(rows[0].remarks, '第一行\n第二行');
    assert.equal(rows[1].name, 'QA 二');
});
test('ordinary comma and tab formats remain compatible', () => {
    assert.equal(parse('QA,https://pan.quark.cn/s/one,电影,备注', cloud)[0].type, '电影');
    assert.equal(parse('QA\thttps://pan.quark.cn/s/one\t电影\t备注', cloud)[0].remarks, '备注');
});
test('quoted CSV preserves commas, escaped quotes and multiline cells', () => {
    const [row] = parse('"QA, 一",https://example.com/one,电影,"行一\n行二 ""引号"""', cloud);
    assert.equal(row.name, 'QA, 一');
    assert.equal(row.remarks, '行一\n行二 "引号"');
});
test('exported CSV round trip maps headers rather than column positions', () => {
    const [row] = parse('\ufeffID,标题,链接,云盘名称,类型,备注\r\n"7","QA, 一","https://pan.quark.cn/s/one","夸克网盘","电影","行一\n行二"', cloud);
    assert.equal(row.name, 'QA, 一');
    assert.equal(row.share_link, 'https://pan.quark.cn/s/one');
    assert.equal(row.remarks, '行一\n行二');
});
test('structured-looking text inside a CSV cell stays in that cell', () => {
    const [row] = parse('ID,标题,链接,备注\n1,QA,https://example.com/one,"说明\n标题: 原始文件名"', cloud);
    assert.equal(row.name, 'QA');
    assert.equal(row.remarks, '说明\n标题: 原始文件名');
});
test('invalid CSV rows remain visible to the per-row failure handler', () => {
    const rows = parse('QA,https://example.com/one\n错误行,not-a-link', cloud);
    assert.equal(rows.length, 2);
    assert.equal(rows[1].share_link, 'not-a-link');
    assert.equal(isValidLink(rows[1].share_link), false);
});
test('unclosed CSV quotes report an actionable error', () => {
    assert.throws(() => parse('"QA,https://example.com', cloud), /引号未闭合/);
});
test('empty and unrecognizable prose produce no fake resources', () => {
    assert.deepEqual(parse(' \n '), []);
    assert.deepEqual(parse('不是资源链接'), []);
});
test('supported protocols pass link validation', () => {
    for (const link of ['https://pan.quark.cn/s/one?pwd=abcd', 'http://example.com', 'magnet:?xt=urn:btih:abcdef&dn=QA', 'thunder://QUFodHRwOi8vZXhhbXBsZS5jb21aWg==', 'ed2k://|file|QA.mkv|123|' + 'a'.repeat(32) + '|/']) assert.equal(isValidLink(link), true, link);
});
test('invalid or unsafe protocols are rejected', () => {
    for (const link of ['这不是网盘链接', 'javascript:alert(1)', 'data:text/html,x', 'http://', 'https:///invalid', 'https://example.com:0', 'https://example.com/a b', 'https://user:secret@example.com', 'https://example.com\\other', 'magnet:?dn=no-hash']) assert.equal(isValidLink(link), false, link);
});
