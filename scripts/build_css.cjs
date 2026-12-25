const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const {parseArgs} = require('node:util');
const {spawnSync} = require('node:child_process');
const postcss = require('postcss');

const ROOT = path.resolve(__dirname, '..');
const CONTENT = Object.freeze([
  '"../templates/**/*.html"', '"../themes/**/*.html"', '"../static/js/**/*.js"', '"../themes/**/*.js"',
  'inline("{hover:,dark:,}{bg,text,border}-{slate,gray,red,green,blue,indigo,amber,emerald,yellow,purple,orange}-{50,{100..900..100}}")'
]);
const BUILDS = Object.freeze([
  {input: 'tailwind.css', output: 'tailwind.css'},
  {input: 'tailwind-public.css', output: 'tailwind-public.css'}
]);
const IMPORTS = {
  'tailwind.css': ['"tailwindcss/theme.css" layer(theme)', '"tailwindcss/preflight.css" layer(base)',
    '"tailwindcss/utilities.css" layer(utilities) source(none)', '"./tailwind-compat.css"', '"./tailwind-admin.css"'],
  'tailwind-public.css': ['"tailwindcss/theme.css" layer(theme)',
    '"tailwindcss/utilities.css" layer(utilities) source(none)', '"./tailwind-compat.css"'],
  'tailwind-compat.css': [], 'tailwind-admin.css': []
};

function validateInput(input, name = 'tailwind.css') {
  if (!Object.hasOwn(IMPORTS, name) || typeof input !== 'string' || Buffer.byteLength(input, 'utf8') > 1024 * 1024) {
    throw new Error('CSS_INPUT_POLICY: stylesheet exceeds the reviewed source limit');
  }
  let css;
  try { css = postcss.parse(input); }
  catch { throw new Error('CSS_INPUT_POLICY: invalid stylesheet'); }
  const imports = [], sources = [];
  css.walkAtRules(rule => {
    const type = rule.name.toLowerCase();
    if (['config', 'plugin', 'reference', 'tailwind'].includes(type)) {
      throw new Error('CSS_INPUT_POLICY: executable configs and legacy directives are refused');
    }
    if (['import', 'source'].includes(type)) {
      if (rule.parent.type !== 'root' || rule.nodes || rule.name !== type) throw new Error('CSS_INPUT_POLICY: invalid source directive');
      (type === 'import' ? imports : sources).push(rule.params.trim());
    }
  });
  const expectedSources = BUILDS.some(build => build.input === name) ? CONTENT : [];
  if (JSON.stringify(imports) !== JSON.stringify(IMPORTS[name]) || JSON.stringify(sources) !== JSON.stringify(expectedSources)) {
    throw new Error('CSS_CONTENT_POLICY: only reviewed imports and fixed local sources are allowed');
  }
}

function validateSources(root = ROOT) {
  for (const name of Object.keys(IMPORTS)) validateInput(fs.readFileSync(path.join(root, 'assets', name), 'utf8'), name);
}

function flattenLayers(input) {
  // Existing application/theme CSS is unlayered. Preserve its v3 specificity
  // relationship instead of letting every custom element rule beat utilities.
  const css = postcss.parse(input);
  css.walkAtRules('layer', rule => rule.nodes ? rule.replaceWith(...rule.nodes) : rule.remove());
  return css.toString();
}

function buildCss(outputDirectory, options = {}) {
  validateSources();
  const output = path.resolve(ROOT, outputDirectory || 'static/css');
  const cli = path.join(ROOT, 'scripts/compile_css.cjs');
  const temporaryRoot = path.resolve(os.tmpdir());
  const stage = fs.mkdtempSync(path.join(temporaryRoot, 'pan-tailwind4-'));
  const run = options.run || spawnSync;
  try {
    const artifacts = [];
    for (const build of BUILDS) {
      const target = path.join(stage, build.output);
      const result = run(process.execPath, [cli, build.input, target],
        {cwd: ROOT, stdio: 'inherit', timeout: 120000, windowsHide: true});
      if (result.error || result.status !== 0) throw new Error('CSS_BUILD_FAILED: ' + build.output);
      let css;
      try { css = flattenLayers(fs.readFileSync(target, 'utf8')); }
      catch { throw new Error('CSS_BUILD_INVALID'); }
      if (!css.includes('tailwindcss v4.') || css.length < 1000) throw new Error('CSS_BUILD_INVALID');
      artifacts.push({name: build.output, css});
    }
    // Neither artifact is published until both compilers/parsers have succeeded.
    fs.mkdirSync(output, {recursive: true});
    for (const artifact of artifacts) fs.writeFileSync(path.join(output, artifact.name), artifact.css);
  } finally {
    if (path.dirname(stage) !== temporaryRoot || !path.basename(stage).startsWith('pan-tailwind4-')) throw new Error('CSS_TEMP_INVALID');
    fs.rmSync(stage, {recursive: true, force: true});
  }
}

function main(args = process.argv.slice(2)) {
  const {values} = parseArgs({args, strict: true, allowPositionals: false,
    options: {'output-dir': {type: 'string'}}});
  if (values['output-dir'] !== undefined && (!values['output-dir'].trim() || values['output-dir'].includes('\0'))) {
    throw new Error('CSS_OUTPUT_INVALID');
  }
  buildCss(values['output-dir']);
}

if (require.main === module) {
  try { main(); }
  catch (error) { console.error(error.message); process.exitCode = 1; }
}

module.exports = {validateInput, validateSources, flattenLayers, buildCss, main};
