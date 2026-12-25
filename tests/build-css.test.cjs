const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const {test} = require('node:test');
const {spawnSync} = require('node:child_process');
const postcss = require('postcss');
const parser = require('postcss-selector-parser');
const {validateInput, validateSources, flattenLayers, buildCss, main} = require('../scripts/build_css.cjs');
const ROOT = path.resolve(__dirname, '..');
const read = name => fs.readFileSync(path.join(ROOT, 'assets', name), 'utf8');

function temporary(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'pan-css4-test-'));
  t.after(() => fs.rmSync(root, {recursive: true, force: true}));
  return root;
}

test('both entries and shared styles obey the fixed import/source boundary', () => {
  assert.doesNotThrow(() => validateSources());
  for (const name of ['tailwind.css', 'tailwind-public.css', 'tailwind-compat.css', 'tailwind-admin.css']) {
    assert.doesNotThrow(() => validateInput(read(name), name));
  }
});

test('raw content, automatic discovery, imports, extra globs and executable configs are refused', () => {
  const input = read('tailwind.css');
  for (const changed of [input.replace('source(none)', ''), input.replace('../templates/**/*.html', '../static/uploads/**'),
    input + '@source inline("unreviewed");', input + '@import "https://remote.invalid/x.css";',
    input + '@config "other.cjs";', input + '@plugin "other";', input + '@reference "other.css";',
    input + '@tailwind utilities;', input + '@SOURCE "other";', input + '.x{@source "other";}']) {
    assert.throws(() => validateInput(changed), /CSS_(CONTENT|INPUT)_POLICY/);
  }
});

test('invalid, oversized, unknown entry and shared-file import injection are rejected', () => {
  for (const input of [null, '', '.broken{', 'x'.repeat(1024 * 1024 + 1)]) {
    assert.throws(() => validateInput(input), /CSS_(CONTENT|INPUT)_POLICY/);
  }
  assert.throws(() => validateInput(read('tailwind.css'), '../.env'), /CSS_INPUT_POLICY/);
  assert.throws(() => validateInput(read('tailwind-compat.css') + '@import "x";', 'tailwind-compat.css'), /CSS_CONTENT_POLICY/);
  assert.doesNotThrow(() => validateInput('/* @import "not-active" */' + read('tailwind.css')));
});

test('CSS AST layer flattening preserves declarations, media, important rules and order', () => {
  const result = flattenLayers('@layer theme,base,utilities;@layer theme{:root{--x:1}}@layer utilities{.a{color:red!important}@media(min-width:1px){.a{color:blue}}}');
  assert.doesNotMatch(result, /@layer/);
  assert.ok(result.indexOf('--x:1') < result.indexOf('color:red'));
  assert.match(result, /color:red!important/);
  assert.match(result, /@media/);
});

test('failed first or second compiler never publishes partial CSS', t => {
  for (const failed of [1, 2]) {
    const output = path.join(temporary(t), 'output');
    fs.mkdirSync(output);
    fs.writeFileSync(path.join(output, 'tailwind.css'), 'keep original');
    let calls = 0;
    assert.throws(() => buildCss(output, {run(executable, args, options) {
      assert.equal(executable, process.execPath);
      assert.equal(options.shell, undefined);
      assert.equal(options.timeout, 120000);
      assert.equal(options.windowsHide, true);
      assert.equal(options.cwd, ROOT);
      assert.equal(args[0], path.join(ROOT, 'scripts/compile_css.cjs'));
      calls++;
      if (calls === failed) return {status: 1};
      fs.writeFileSync(args[2], '/*! tailwindcss v4.3.3 */' + '.x{color:red}'.repeat(100));
      return {status: 0};
    }}), /CSS_BUILD_FAILED/);
    assert.equal(calls, failed);
    assert.equal(fs.readFileSync(path.join(output, 'tailwind.css'), 'utf8'), 'keep original');
    assert.equal(fs.existsSync(path.join(output, 'tailwind-public.css')), false);
  }
});

test('invalid compiler artifacts and timeout errors are not published', t => {
  for (const result of [{status: null, error: new Error('timeout')}, {status: 0}]) {
    const output = path.join(temporary(t), 'missing-output');
    assert.throws(() => buildCss(output, {run(executable, args) {
      fs.writeFileSync(args[2], 'invalid stylesheet');
      return result;
    }}), /CSS_BUILD_(FAILED|INVALID)/);
    assert.equal(fs.existsSync(output), false);
  }
});

test('CLI refuses config, watch, arbitrary source, positions and invalid output', () => {
  for (const args of [['--config', 'x'], ['--watch'], ['--content', 'raw'], ['input.css'], ['--output-dir', ' '], ['--output-dir', 'x\0y']]) {
    assert.throws(() => main(args));
  }
});

test('isolated real builds reproduce both checked-in v4 assets', t => {
  const output = temporary(t);
  const result = spawnSync(process.execPath, ['scripts/build_css.cjs', '--output-dir', output], {
    cwd: ROOT, encoding: 'utf8', timeout: 30000, maxBuffer: 1024 * 1024
  });
  assert.equal(result.error, undefined, result.error?.message);
  assert.equal(result.status, 0, result.stderr);
  for (const name of ['tailwind.css', 'tailwind-public.css']) {
    assert.deepEqual(fs.readFileSync(path.join(output, name)), fs.readFileSync(path.join(ROOT, 'static/css', name)));
  }
});

test('all 1610 actual v3 utility classes and dynamic color variants remain available', () => {
  const contract = require('./fixtures/tailwind-v3-contract.json');
  assert.equal(contract.classes.length, 1610);
  for (const name of ['tailwind.css', 'tailwind-public.css']) {
    const classes = new Set();
    const css = postcss.parse(fs.readFileSync(path.join(ROOT, 'static/css', name), 'utf8'));
    css.walkRules(rule => parser().astSync(rule.selector).walkClasses(node => classes.add(node.value)));
    assert.deepEqual(contract.classes.filter(name => !classes.has(name)), [], name);
    css.walkAtRules('layer', () => assert.fail('Unflattened cascade layer'));
  }
});

test('public CSS keeps preflight disabled while admin CSS retains its reset', () => {
  const admin = fs.readFileSync(path.join(ROOT, 'static/css/tailwind.css'), 'utf8');
  const publicCss = fs.readFileSync(path.join(ROOT, 'static/css/tailwind-public.css'), 'utf8');
  assert.match(admin, /box-sizing:border-box/);
  assert.doesNotMatch(publicCss, /box-sizing:border-box/);
  assert.match(admin, /tailwindcss v4\.3\.3/);
  assert.match(publicCss, /tailwindcss v4\.3\.3/);
});

test('legacy colors, form defaults, shrinking and outline compatibility are explicit', () => {
  const compat = postcss.parse(read('tailwind-compat.css'));
  const values = new Map();
  compat.walkDecls(decl => values.set(decl.prop, decl.value));
  assert.equal([...values.keys()].filter(name => name.startsWith('--color-')).length, 242);
  assert.equal(values.get('--color-blue-600'), '#2563eb');
  assert.equal(values.get('--color-slate-900'), '#0f172a');
  assert.equal(values.get('--default-ring-width'), '3px');
  assert.match(read('tailwind-compat.css'), /@utility flex-shrink-0/);
  assert.match(read('tailwind-compat.css'), /outline: 2px solid transparent/);
  assert.match(read('tailwind-admin.css'), /input::placeholder/);
  assert.match(read('tailwind-admin.css'), /\.admin-sidebar\.open\s*\{\s*translate:\s*0;/);
});
