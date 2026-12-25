const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {spawnSync} = require('node:child_process');
const test = require('node:test');

const root = path.resolve(__dirname, '..');
const tailwind = path.dirname(require.resolve('tailwindcss/package.json'));
const parserPath = require.resolve('postcss-selector-parser', {paths: [tailwind]});
const parser = require(parserPath);
const postcss = require('postcss');

test('selector parser retains class walking and escaped selector serialization', () => {
  const input = '.hover\\:bg-red-500:hover > .w-1\\/2[data-value="a,b"]:is(.dark *, .light *)';
  const ast = parser().astSync(input);
  assert.equal(ast.toString(), input);
  const copy = ast.clone();
  copy.walkClasses(node => { node.value = 'scope-' + node.value; });
  assert.equal(copy.toString(), '.scope-hover\\:bg-red-500:hover > .scope-w-1\\/2[data-value="a,b"]:is(.scope-dark *, .scope-light *)');
  assert.equal(ast.toString(), input);
});

test('all existing compiled CSS selectors round trip without changes', () => {
  let total = 0;
  for (const name of ['tailwind.css', 'tailwind-public.css']) {
    const css = postcss.parse(fs.readFileSync(path.join(root, 'static/css', name), 'utf8'));
    css.walkRules(rule => {
      assert.equal(parser().processSync(rule.selector), rule.selector);
      total += 1;
    });
  }
  assert.ok(total > 1000, total);
});

test('flat selector parsing completes in a bounded isolated child', () => {
  const source = `const parser = require(process.argv[1]);
    const value = '.a'.repeat(100000);
    const ast = parser().astSync(value);
    console.log(JSON.stringify({count: ast.nodes[0].nodes.length, same: ast.toString() === value}));`;
  const result = spawnSync(process.execPath, ['-e', source, parserPath], {
    cwd: root, encoding: 'utf8', timeout: 5000, maxBuffer: 65536
  });
  assert.equal(result.error, undefined, result.error && result.error.message);
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual(JSON.parse(result.stdout), {count: 100000, same: true});
});
