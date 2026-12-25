const assert = require('node:assert/strict');
const {test} = require('node:test');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {snapshotHash, validateManifest, validateBoundary, reviewReport, audit, main} = require('../scripts/audit_node.cjs');
const ROOT = path.resolve(__dirname, '..');
const POLICY = require('../docs/node-build-policy.json');
const MANIFEST = require('../package.json');
const LOCK = require('../package-lock.json');
const clone = value => structuredClone(value);
const report = () => ({auditReportVersion: 2, vulnerabilities: {}, metadata: {vulnerabilities: {info: 0, low: 0, moderate: 0, high: 0, critical: 0, total: 0}}});

function temporary(t) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'pan-audit4-test-'));
  t.after(() => fs.rmSync(root, {recursive: true, force: true}));
  return root;
}

test('v4 build-only manifest, integrity-locked tree and source policy pass', () => {
  assert.doesNotThrow(() => validateBoundary(ROOT, POLICY));
  assert.doesNotThrow(() => validateManifest(MANIFEST, LOCK));
});

test('clean scan passes without exceptions and never approves the whole release', () => {
  assert.deepEqual(reviewReport(report(), 0), {schema_version: 1, gate_passed: true, scan_clean: true, audit_exit_code: 0,
    accepted_risk: null, accepted_findings: 0, vulnerabilities: report().metadata.vulnerabilities, release_approved: false});
});

test('every vulnerability severity fails the gate, including the historical braces advisory', () => {
  for (const severity of ['info', 'low', 'moderate', 'high', 'critical']) {
    const value = report();
    value.vulnerabilities.braces = {name: 'braces', severity, via: [{url: 'https://github.com/advisories/GHSA-vfj7-8cjw-p6xm'}]};
    value.metadata.vulnerabilities[severity] = value.metadata.vulnerabilities.total = 1;
    const result = reviewReport(value, 1);
    assert.equal(result.gate_passed, false);
    assert.equal(result.accepted_findings, 0);
    assert.equal(result.accepted_risk, null);
  }
});

test('malformed reports, omitted counts and conflicting exit statuses never count as clean', () => {
  for (const value of [null, {}, {...report(), error: {}}, {...report(), auditReportVersion: 3}, {...report(), vulnerabilities: []},
    {...report(), metadata: {}}, {...report(), vulnerabilities: {bad: null}}]) assert.throws(() => reviewReport(value, 0));
  for (const total of [null, -1, 1, 1.5, '0']) {
    const value = report();
    value.metadata.vulnerabilities.total = total;
    assert.throws(() => reviewReport(value, 0), /NODE_AUDIT_COUNTS_INVALID/);
  }
  assert.throws(() => reviewReport(report(), 1), /NODE_AUDIT_COUNTS_INVALID/);
  assert.throws(() => reviewReport(report(), 2), /NODE_AUDIT_REPORT_INVALID/);
});

test('runtime declarations, workspaces, old overrides and pretest patch hooks fail', () => {
  for (const changed of [{dependencies: {braces: '3.0.3'}}, {optionalDependencies: {braces: '3.0.3'}},
    {peerDependencies: {braces: '3.0.3'}}, {workspaces: ['packages/*']}, {overrides: {}},
    {scripts: {...MANIFEST.scripts, pretest: 'node scripts/braces_patch.cjs'}}, {engines: {node: '>=18'}},
    {devDependencies: {...MANIFEST.devDependencies, tailwindcss: '3.4.19'}}]) {
    assert.throws(() => validateManifest({...clone(MANIFEST), ...changed}, LOCK), /NODE_BUILD_ONLY_REQUIRED/);
  }
});

test('forbidden nested packages, non-dev files, local tarballs and wrong integrity are rejected', () => {
  for (const name of ['braces', 'chokidar', 'fast-glob', 'micromatch', '@parcel/watcher', '@tailwindcss/cli']) {
    const lock = clone(LOCK);
    lock.packages['node_modules/parent/node_modules/' + name] = {dev: true, resolved: 'https://registry.npmjs.org/x', integrity: 'sha512-YQ=='};
    assert.throws(() => validateManifest(MANIFEST, lock), /NODE_BUILD_ONLY_REQUIRED/);
  }
  for (const changed of [{dev: false}, {resolved: 'file:other.tgz'}, {integrity: ''}]) {
    const lock = clone(LOCK);
    Object.assign(lock.packages['node_modules/tailwindcss'], changed);
    assert.throws(() => validateManifest(MANIFEST, lock), /NODE_BUILD_ONLY_REQUIRED/);
  }
  const lock = clone(LOCK);
  lock.packages['node_modules/tailwindcss'].version = '4.3.4';
  assert.throws(() => validateManifest(MANIFEST, lock), /NODE_DEPENDENCY_VERSION_CHANGED/);
});

test('changed policy, source snapshots, path traversal and shrinkwrap fail closed', t => {
  for (const changed of [{id: 'old'}, {tailwind_version: '3.4.17'}, {allow_vulnerabilities: true}, {schema_version: 2}]) {
    assert.throws(() => validateBoundary(ROOT, {...clone(POLICY), ...changed}), /NODE_BUILD_POLICY_INVALID/);
  }
  const extra = clone(POLICY);
  extra.snapshots['../.env'] = 'a'.repeat(64);
  assert.throws(() => validateBoundary(ROOT, extra), /NODE_BUILD_SCOPE_CHANGED/);
  for (const name of Object.keys(POLICY.snapshots)) {
    const policy = clone(POLICY);
    policy.snapshots[name] = '0'.repeat(64);
    assert.throws(() => validateBoundary(ROOT, policy), /NODE_BUILD_SNAPSHOT_CHANGED/);
  }
  const root = temporary(t);
  fs.writeFileSync(path.join(root, 'npm-shrinkwrap.json'), '{}');
  assert.throws(() => validateBoundary(root, POLICY), /NODE_LOCK_AUTHORITY_CHANGED/);
});

test('snapshot canonicalization tolerates formatting, not code changes', () => {
  assert.equal(snapshotHash('a.json', '{"a":1}'), snapshotHash('a.json', '{\r\n "a": 1\r\n}'));
  assert.equal(snapshotHash('a.cjs', 'a\nb'), snapshotHash('a.cjs', 'a\r\nb'));
  assert.notEqual(snapshotHash('a.cjs', 'a'), snapshotHash('a.cjs', 'b'));
});

test('audit command scans all dependency categories and preserves exact raw bytes', t => {
  const output = temporary(t), raw = JSON.stringify(report(), null, 2) + '\n';
  const result = audit(output, {npmCli: __filename, spawn(executable, args, options) {
    assert.equal(executable, process.execPath);
    for (const required of ['--include=dev', '--include=optional', '--include=peer', '--audit-level=info',
      '--package-lock-only=true', '--registry=https://registry.npmjs.org', '--offline=false', '--audit=true', '--prefix=' + ROOT]) {
      assert.ok(args.includes(required), required);
    }
    assert.equal(options.shell, undefined);
    assert.equal(options.windowsHide, true);
    assert.equal(options.timeout, 60000);
    return {status: 0, stdout: raw, stderr: 'retained'};
  }});
  assert.equal(result.gate_passed, true);
  assert.equal(fs.readFileSync(path.join(output, 'audit.raw.json'), 'utf8'), raw);
  assert.equal(fs.readFileSync(path.join(output, 'audit.stderr.txt'), 'utf8'), 'retained');
});

test('new alerts, timeout, broken JSON and network failures retain evidence and fail', t => {
  const high = report();
  high.vulnerabilities.new = {severity: 'high'};
  high.metadata.vulnerabilities.high = high.metadata.vulnerabilities.total = 1;
  for (const response of [{status: 1, stdout: JSON.stringify(high)}, {status: 1, stdout: 'broken'},
    {status: 2, stdout: '{"error":{"code":"ENOAUDIT"}}'}, {status: null, error: new Error('timeout'), stdout: 'partial'}]) {
    const output = temporary(t);
    assert.equal(audit(output, {npmCli: __filename, spawn: () => response}).gate_passed, false);
    assert.equal(fs.readFileSync(path.join(output, 'audit.raw.json'), 'utf8'), response.stdout);
  }
});

test('existing evidence is never overwritten and extra CLI flags are refused', t => {
  const output = temporary(t);
  fs.writeFileSync(path.join(output, 'review.json'), 'keep');
  assert.throws(() => audit(output), /NODE_AUDIT_OUTPUT_EXISTS/);
  assert.equal(fs.readFileSync(path.join(output, 'review.json'), 'utf8'), 'keep');
  for (const args of [['--force'], ['--registry', 'https://other.test'], ['position'], ['--output-dir', ''], ['--output-dir', '\0']]) {
    assert.throws(() => main(args));
  }
});

test('CI keeps the mandatory audit and raw artifacts without ignoring failure', () => {
  const workflow = require('yaml').parse(fs.readFileSync(path.join(ROOT, '.github/workflows/checks.yml'), 'utf8'));
  const step = workflow.jobs.tests.steps.find(step => step.run === 'npm run audit:node');
  assert.ok(step);
  assert.equal(step.if, undefined);
  assert.equal(step['continue-on-error'], undefined);
  const upload = workflow.jobs.tests.steps.find(step => step.uses?.startsWith('actions/upload-artifact@'));
  assert.equal(upload.if, 'always()');
  assert.equal(upload.with.path, 'output/checks');
});
