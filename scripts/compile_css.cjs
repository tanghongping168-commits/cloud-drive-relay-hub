const fs = require('node:fs');
const path = require('node:path');
const {compile, optimize} = require('@tailwindcss/node');
const {Scanner} = require('@tailwindcss/oxide');
const {validateSources, flattenLayers} = require('./build_css.cjs');

const ROOT = path.resolve(__dirname, '..');

async function compileCss(name, output) {
  if (!['tailwind.css', 'tailwind-public.css'].includes(name) || !path.isAbsolute(output)) throw new Error('CSS_COMPILER_ARGUMENTS');
  validateSources();
  const input = path.join(ROOT, 'assets', name);
  const compiler = await compile(fs.readFileSync(input, 'utf8'), {
    base: path.dirname(input), from: input, onDependency() {}
  });
  if (compiler.root !== 'none' || compiler.sources.length !== 4) throw new Error('CSS_AUTODETECTION_REFUSED');
  const scanner = new Scanner({sources: compiler.sources});
  const css = compiler.build(scanner.scan());
  fs.writeFileSync(output, optimize(flattenLayers(css), {file: name, minify: true}).code);
}

if (require.main === module) {
  if (process.argv.length !== 4) { console.error('CSS_COMPILER_ARGUMENTS'); process.exitCode = 1; }
  else compileCss(process.argv[2], process.argv[3]).catch(error => { console.error(error.message); process.exitCode = 1; });
}

module.exports = {compileCss};
