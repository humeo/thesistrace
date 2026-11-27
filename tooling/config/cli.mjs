import { initializeCompute, initializeWorker, liveTushareEnvironment, root } from './configuration.mjs';
import { fail, report } from './errors.mjs';
import { CommandError, run } from '../process.mjs';

try {
  const [action, target, ...extra] = process.argv.slice(2);
  if (extra.length) fail('CONFIG_USAGE_INVALID');
  if (action === 'init' && target === undefined) {
    initializeWorker();
    console.log('Created apps/web/.dev.vars.local.');
  } else if (action === 'init' && ['--production', '--qualification'].includes(target)) {
    initializeCompute(target.slice(2));
    console.log('Created the private Contabo compute configuration.');
  } else if (action === 'live-tushare' && target === undefined) {
    await run('uv', ['run', '--project', 'apps/core', 'python', 'apps/core/tools/check_live_tushare.py'], {
      cwd: root, env: liveTushareEnvironment(),
    });
  } else fail('CONFIG_USAGE_INVALID');
} catch (error) {
  if (error instanceof CommandError) process.exitCode = error.status;
  else report(error);
}
