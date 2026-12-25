const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const {parseArgs, isDeepStrictEqual} = require('node:util');
const {spawnSync} = require('node:child_process');

const ROOT = path.resolve(__dirname, '..');
const SNAPSHOTS = ['package.json', 'package-lock.json', 'scripts/build_css.cjs', 'scripts/compile_css.cjs',
  'assets/tailwind.css', 'assets/tailwind-public.css', 'assets/tailwind-compat.css', 'assets/tailwind-admin.css',
  '.dockerignore', 'Dockerfile', 'deploy/Dockerfile.distribution'];
const DEPENDENCIES = {'tailwindcss': '4.3.3', '@tailwindcss/node': '4.3.3', '@tailwindcss/oxide': '4.3.3',
  'postcss': '8.5.30', 'postcss-selector-parser': '7.1.6', 'yaml': '2.9.1'};
const FORBIDDEN = /(?:^|\/)node_modules\/(?:braces|chokidar|fast-glob|micromatch|@parcel\/watcher|@tailwindcss\/cli)(?:\/|$)/;
const LEVELS = ['info', 'low', 'moderate', 'high', 'critical'];

function requireTrue(condition, code) {
  if (!condition) throw new Error(code);
}

function snapshotHash(name, text) {
  // Match source snapshots across LF/CRLF checkouts; JSON ignores indentation.
  const source = name.endsWith('.json') ? JSON.stringify(JSON.parse(text)) : text.replace(/\r\n/g, '\n');
  return crypto.createHash('sha256').update(source).digest('hex');
}

function validateManifest(manifest, lock) {
  requireTrue(manifest && lock && lock.lockfileVersion === 3 && lock.packages?.['']
    && manifest.workspaces === undefined && lock.packages[''].workspaces === undefined
    && ['dependencies', 'optionalDependencies', 'peerDependencies'].every(key =>
      Object.keys(manifest[key] || {}).length === 0 && Object.keys(lock.packages[''][key] || {}).length === 0)
    && isDeepStrictEqual(manifest.devDependencies, DEPENDENCIES)
    && isDeepStrictEqual(manifest.devDependencies, lock.packages[''].devDependencies)
    && manifest.overrides === undefined && manifest.engines?.node === '>=22.0.0'
    && manifest.scripts?.pretest === undefined
    && manifest.scripts?.['build:css'] === 'node scripts/build_css.cjs'
    && Object.entries(lock.packages).every(([name, pkg]) => !name || (pkg.dev === true
      && !FORBIDDEN.test(name) && /^https:\/\/registry\.npmjs\.org\//.test(pkg.resolved || '')
      && /^sha512-[A-Za-z0-9+/]+=*$/.test(pkg.integrity || ''))), 'NODE_BUILD_ONLY_REQUIRED');
  for (const [name, version] of Object.entries(DEPENDENCIES)) {
    requireTrue(lock.packages['node_modules/' + name]?.version === version, 'NODE_DEPENDENCY_VERSION_CHANGED');
  }
}

function validateBoundary(root, policy) {
  requireTrue(policy && policy.schema_version === 1 && policy.id === 'TAILWIND4-BUILD-20261021'
    && policy.tailwind_version === '4.3.3' && policy.allow_vulnerabilities === false, 'NODE_BUILD_POLICY_INVALID');
  requireTrue(isDeepStrictEqual(Object.keys(policy.snapshots || {}).sort(), [...SNAPSHOTS].sort()), 'NODE_BUILD_SCOPE_CHANGED');
  requireTrue(!fs.existsSync(path.join(root, 'npm-shrinkwrap.json')), 'NODE_LOCK_AUTHORITY_CHANGED');
  for (const file of SNAPSHOTS) {
    requireTrue(snapshotHash(file, fs.readFileSync(path.join(root, file), 'utf8')) === policy.snapshots[file],
      'NODE_BUILD_SNAPSHOT_CHANGED: ' + file);
  }
  const manifest = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'));
  const lock = JSON.parse(fs.readFileSync(path.join(root, 'package-lock.json'), 'utf8'));
  validateManifest(manifest, lock);
  const build = require(path.join(root, 'scripts/build_css.cjs'));
  build.validateSources(root);
  return lock;
}

function reviewReport(report, exitCode) {
  requireTrue(report && report.auditReportVersion === 2 && !report.error
    && report.vulnerabilities && typeof report.vulnerabilities === 'object' && !Array.isArray(report.vulnerabilities)
    && report.metadata?.vulnerabilities && [0, 1].includes(exitCode), 'NODE_AUDIT_REPORT_INVALID');
  const records = report.vulnerabilities;
  const names = Object.keys(records);
  const counts = report.metadata.vulnerabilities;
  for (const level of LEVELS) {
    requireTrue(Number.isSafeInteger(counts[level]) && counts[level] >= 0
      && counts[level] === names.filter(name => records[name]?.severity === level).length, 'NODE_AUDIT_COUNTS_INVALID');
  }
  requireTrue(counts.total === names.length && LEVELS.reduce((sum, level) => sum + counts[level], 0) === names.length
    && exitCode === (names.length ? 1 : 0), 'NODE_AUDIT_COUNTS_INVALID');
  return {schema_version: 1, gate_passed: names.length === 0, scan_clean: names.length === 0, audit_exit_code: exitCode,
    accepted_risk: null, accepted_findings: 0,
    vulnerabilities: counts, release_approved: false};
}

function audit(outputDirectory, options = {}) {
  const root = options.root || ROOT;
  const output = path.resolve(root, outputDirectory);
  const files = ['audit.raw.json', 'audit.stderr.txt', 'review.json'];
  fs.mkdirSync(output, {recursive: true});
  requireTrue(files.every(file => !fs.existsSync(path.join(output, file))), 'NODE_AUDIT_OUTPUT_EXISTS');
  // npm supplies its own CLI path in npm run on Windows/Linux; never use cmd /c
  // or a shell, and never load the application's dotenv or production database.
  const npm = options.npmCli || process.env.npm_execpath;
  requireTrue(typeof npm === 'string' && path.isAbsolute(npm) && fs.existsSync(npm), 'NODE_AUDIT_USE_NPM_RUN');
  const run = options.spawn || spawnSync;
  const result = run(process.execPath, [npm, 'audit', '--json', '--registry=https://registry.npmjs.org', '--loglevel=error',
    '--include=dev', '--include=optional', '--include=peer', '--audit-level=info', '--package-lock=true',
    '--package-lock-only=true', '--global=false', '--workspaces=false', '--include-workspace-root=true', '--ignore-scripts=true',
    '--prefix=' + root, '--audit=true', '--offline=false', '--prefer-offline=false', '--prefer-online=true'],
    {cwd: root, encoding: 'utf8', timeout: 60000, maxBuffer: 4 * 1024 * 1024, windowsHide: true});
  fs.writeFileSync(path.join(output, files[0]), result.stdout || '', {flag: 'wx'});
  fs.writeFileSync(path.join(output, files[1]), result.stderr || '', {flag: 'wx'});
  let reviewed;
  try {
    requireTrue(!result.error && [0, 1].includes(result.status), 'NODE_AUDIT_COMMAND_FAILED');
    const report = JSON.parse(result.stdout);
    const policy = JSON.parse(fs.readFileSync(path.join(root, 'docs/node-build-policy.json'), 'utf8'));
    validateBoundary(root, policy);
    reviewed = reviewReport(report, result.status);
    reviewed.policy = policy.id;
  } catch (error) {
    reviewed = {schema_version: 1, gate_passed: false, scan_clean: false, audit_exit_code: result.status,
      code: error.message.startsWith('NODE_') ? error.message : 'NODE_AUDIT_REVIEW_FAILED', release_approved: false};
  }
  fs.writeFileSync(path.join(output, files[2]), JSON.stringify(reviewed, null, 2) + '\n', {flag: 'wx'});
  return reviewed;
}

function main(args = process.argv.slice(2)) {
  const {values} = parseArgs({args, strict: true, allowPositionals: false, options: {'output-dir': {type: 'string'}}});
  const output = values['output-dir'] ?? 'output/checks/node-audit';
  requireTrue(Boolean(output.trim()) && !output.includes('\0'), 'NODE_AUDIT_OUTPUT_INVALID');
  const result = audit(output);
  console.log(JSON.stringify(result));
  return result.gate_passed ? 0 : 1;
}

if (require.main === module) {
  try { process.exitCode = main(); }
  catch (error) { console.error(error.message); process.exitCode = 1; }
}

module.exports = {snapshotHash, validateManifest, validateBoundary, reviewReport, audit, main};
