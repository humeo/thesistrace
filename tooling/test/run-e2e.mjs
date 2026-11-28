import { createWriteStream, mkdirSync } from 'node:fs';
import { PassThrough } from 'node:stream';
import { resolve } from 'node:path';
import { run } from 'node:test';
import { spec, tap } from 'node:test/reporters';
import { pipeline } from 'node:stream/promises';
import { execute } from './commands.mjs';

if (process.argv.length > 2) throw new Error('Use THESISTRACE_TEST_PLAYWRIGHT_GREP to select E2E cases');
const evidence = resolve('.local/e2e-runs', `${Date.now()}-${process.pid}`);
mkdirSync(evidence, { recursive: true });
await execute('pnpm', ['--dir', 'apps/web', 'build']);

const directory = 'apps/web/worker/test';
const files = [
  'public-entry.e2e.mjs',
  'cloud-factor.integration.mjs',
  'cloud-portfolio.integration.mjs',
  'completion-events.integration.mjs',
  'experiment-ranking.integration.mjs',
  'factor-backtest.integration.mjs',
  'forward-tracking.integration.mjs',
  'research-batches.integration.mjs',
  'workspace-conversations.integration.mjs',
].map(file => resolve(directory, file));
process.env.THESISTRACE_TEST_DESKTOP = '1';
process.env.THESISTRACE_TEST_EVIDENCE_DIR = evidence;
const filter = process.env.THESISTRACE_TEST_PLAYWRIGHT_GREP;
const tests = run({ files, concurrency: 1, ...(filter && { testNamePatterns: new RegExp(filter) }) });
let matched = 0;
tests.on('test:fail', () => { process.exitCode = 1; });
tests.on('test:pass', data => {
  if (!data.skip && !data.todo && !data.name.endsWith('.mjs')) matched++;
});
const consoleEvents = tests.pipe(new PassThrough({ objectMode: true }));
const evidenceEvents = tests.pipe(new PassThrough({ objectMode: true }));
await Promise.all([
  pipeline(consoleEvents.compose(spec), process.stdout, { end: false }),
  pipeline(evidenceEvents.compose(tap), createWriteStream(resolve(evidence, 'tests.tap'))),
]);
if (!matched && !process.exitCode) throw new Error('E2E selection matched no tests');
console.log('Desktop E2E evidence:', evidence);
