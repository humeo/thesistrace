import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { resolve } from 'node:path';
import { test } from 'node:test';
import { parseEnv } from 'node:util';

const root = resolve(import.meta.dirname, '../..');
const cli = resolve(root, 'tooling/config/cli.mjs');
test('local initialization creates a private Worker cookie key and preserves an existing file', t => {
  const checkout = mkdtempSync(resolve(tmpdir(), 'thesistrace-local-config-'));
  t.after(() => rmSync(checkout, { recursive: true, force: true }));
  cpSync(resolve(root, 'tooling/config'), resolve(checkout, 'tooling/config'), { recursive: true });
  cpSync(resolve(root, 'tooling/process.mjs'), resolve(checkout, 'tooling/process.mjs'));
  const web = resolve(checkout, 'apps/web');
  mkdirSync(web, { recursive: true });
  cpSync(resolve(root, 'apps/web/wrangler.jsonc'), resolve(web, 'wrangler.jsonc'));
  const init = () => spawnSync(process.execPath, [resolve(checkout, 'tooling/config/cli.mjs'), 'init'], {
    cwd: checkout, encoding: 'utf8', env: { ...process.env, THESISTRACE_ENV_FILE: resolve(checkout, 'compute.env') },
  });
  const result = init();
  assert.equal(result.status, 0, result.stderr);
  const file = resolve(web, '.dev.vars.local');
  assert.ok(existsSync(file));
  assert.equal(statSync(file).mode & 0o777, 0o600);
  const original = readFileSync(file, 'utf8');
  const vars = parseEnv(original);
  assert.match(vars.WORKOS_COOKIE_PASSWORD, /^[a-f0-9]{64}$/);
  assert.equal(vars.WORKOS_API_KEY, '');
  assert.ok(!result.stdout.includes(vars.WORKOS_COOKIE_PASSWORD));
  assert.equal(init().status, 2);
  assert.equal(readFileSync(file, 'utf8'), original);
  assert.ok(!existsSync(resolve(checkout, 'compute.env')));
});

function fixture(t) {
  const dir = mkdtempSync(resolve(tmpdir(), 'thesistrace-config-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const file = resolve(dir, 'runtime.env');
  const env = { ...process.env, THESISTRACE_ENV_FILE: file };
  return { dir, file, env };
}
function run(env, ...args) {
  return spawnSync(process.execPath, [cli, ...args], { env, encoding: 'utf8' });
}

test('the isolated Agent receives the research tool contract and its assigned scopes', async () => {
  const { fixtureValues } = await import('../test/environment.mjs');
  const schema = JSON.parse(readFileSync(resolve(root, 'docs/research-api.schema.json'), 'utf8'));
  const tools = JSON.parse(fixtureValues.mcp_deployment_tools);
  assert.deepEqual(tools.toSorted(), Object.keys(schema['x-tools']).toSorted());
  const scopes = JSON.parse(fixtureValues.mcp_agent_scopes);
  assert.deepEqual(scopes.toSorted(), ['research:execute', 'research:read', 'tracking:execute', 'tracking:read']);
});

test('production init creates independent private credentials and requires explicit deployment inputs', t => {
  const f = fixture(t);
  const file = resolve(f.dir, 'production.env');
  const env = { ...f.env, THESISTRACE_ENV_FILE: file };
  const result = run(env, 'init', '--production');
  assert.equal(result.status, 0, result.stderr);
  const values = parseEnv(readFileSync(file, 'utf8'));
  assert.equal(statSync(file).mode & 0o777, 0o600);
  assert.equal(values.THESISTRACE_ENVIRONMENT, 'production');
  assert.equal(values.THESISTRACE_COMPUTE_IMAGE,"");
  const gateway = JSON.parse(readFileSync(resolve(root, 'apps/web/wrangler.jsonc'), 'utf8'));
  assert.deepEqual(gateway.routes, [{ pattern: 'qagentis.com', custom_domain: true }]);
  assert.equal(gateway.vars.THESISTRACE_PUBLIC_ORIGIN, 'https://qagentis.com');
  assert.equal(values.THESISTRACE_INTERNAL_API_ORIGIN, gateway.vars.THESISTRACE_PUBLIC_ORIGIN);
  const tokens=["THESISTRACE_RESEARCH_NODE_A_TOKEN","THESISTRACE_RESEARCH_NODE_B_TOKEN"].map(name=>values[name]);
  assert.equal(new Set(tokens).size,2);
  for(const token of tokens){assert.match(token,/^[a-f0-9]{64}$/);assert.ok(!result.stdout.includes(token));}
  assert.equal(run(env, 'init', '--production').status, 2);
  assert.equal(readFileSync(file, 'utf8').includes(tokens[0]), true);
  const missing = run({ ...env, THESISTRACE_ENV_FILE: '' }, 'init', '--production');
  assert.equal(JSON.parse(missing.stderr).code, 'PRODUCTION_ENV_FILE_PATH_INVALID');
});

for (const [mode, action] of [['qualification', 'status'], ['qualification', 'logs'], ['production', 'status'], ['production', 'logs'], ['production', 'down']]) {
  test(`${mode} ${action} tolerates invalid configuration and selects only its project`, t => {
    const f = fixture(t); writeFileSync(f.file, 'INVALID_CONTENT');
    const log = resolve(f.dir, 'calls.jsonl');
    writeFileSync(resolve(f.dir, 'docker'), `#!${process.execPath}\nconst fs=require('node:fs');const a=process.argv.slice(2);fs.appendFileSync(${JSON.stringify(log)},JSON.stringify(a)+'\\n');if(a[0]==='ps' && a.includes('--format'))console.log('owned-container');if(a[0]==='network' && a[1]==='ls')console.log('owned-network');`, { mode: 0o755 });
    const result = spawnSync(process.execPath, [resolve(root, 'tooling/dev/runtime.mjs'), mode, action], { env: { ...f.env, PATH: `${f.dir}:${process.env.PATH}` }, encoding: 'utf8' });
    assert.equal(result.status, 0, result.stderr);
    const calls = readFileSync(log, 'utf8').trim().split('\n').map(JSON.parse);
    assert.ok(calls.filter(a => a[0] === 'ps' || a[1] === 'ls').every(a => a.includes(`label=com.docker.compose.project=${mode === 'production' ? 'thesistrace-compute' : 'thesistrace-qualification-compute'}`)));
    assert.ok(calls.every(a => !a.includes('compose') && !a.includes('volume')));
    if (action === 'down') assert.deepEqual(calls.filter(a => a[0] === 'stop' || a[0] === 'rm' || a[1] === 'rm'), [['stop', 'owned-container'], ['rm', 'owned-container'], ['network', 'rm', 'owned-network']]);
  });
}

test('failed log attachment terminates and waits for other log processes', t => {
  const f = fixture(t), ready = resolve(f.dir, 'ready'), stopped = resolve(f.dir, 'stopped');
  writeFileSync(resolve(f.dir, 'docker'), `#!${process.execPath}
const fs=require('node:fs'); const args=process.argv.slice(2);
if(args[0]==='ps'){console.log('live-container\\ngone-container');process.exit(0);}
if(args.at(-1)==='live-container'){
  fs.writeFileSync(${JSON.stringify(ready)},'ready');
  process.on('SIGTERM',()=>{fs.writeFileSync(${JSON.stringify(stopped)},'stopped');process.exit(0);});
  setInterval(()=>{},100);
}else{
  const deadline=Date.now()+3000;
  const check=()=>{if(fs.existsSync(${JSON.stringify(ready)}))process.exit(19);if(Date.now()>deadline)process.exit(20);setTimeout(check,10);};check();
}
`, { mode: 0o755 });
  const result = spawnSync(process.execPath, [resolve(root, 'tooling/dev/runtime.mjs'), 'production', 'logs'], {
    env: { ...f.env, PATH: `${f.dir}:${process.env.PATH}` }, encoding: 'utf8', timeout: 6000,
  });
  assert.equal(result.error, undefined, result.error?.message);
  assert.equal(result.status, 19, result.stderr);
  assert.equal(readFileSync(stopped, 'utf8'), 'stopped');
});
