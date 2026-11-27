import { computeEnvironment, marketEnvironment, root } from '../config/configuration.mjs';
import { fail, report } from '../config/errors.mjs';
import { nodeRegistrationSql } from '../config/production.mjs';
import { CommandError, run } from '../process.mjs';
import { existing } from './existing.mjs';

try {
  const [mode, action, ...args] = process.argv.slice(2);
  if (!['production', 'qualification'].includes(mode)) fail('RUNTIME_USAGE_INVALID');
  const project = mode === 'production' ? 'thesistrace-compute' : 'thesistrace-qualification-compute';
  if (args.length && !['logs', 'run', 'update-data', 'adopt-data'].includes(action)) fail('RUNTIME_USAGE_INVALID');
  if (action === 'update-data' || action === 'adopt-data') {
    const collect = action === 'update-data';
    if (args.length !== 1 || !(collect ? /^\d{4}-\d{2}-\d{2}$/ : /^data_[0-9a-f]{64}$/).test(args[0])) {
      fail('RUNTIME_USAGE_INVALID');
    }
    await run('docker', ['compose', '--project-name', project + '-market', '--env-file', '/dev/null',
      '--file', root + '/deploy/compose.market.yaml', 'run', '--rm', '--no-deps', '-T', 'market',
      ...(collect ? ['update', '--through'] : ['adopt', '--data-ref']), args[0]],
    { env: marketEnvironment(mode, collect) });
  } else if (['down', 'status', 'logs'].includes(action)) {
    await existing(project, action, args);
  } else if (action === 'node-identities') {
    process.stdout.write(nodeRegistrationSql(computeEnvironment(mode)));
  } else {
    if (!['validate', 'up', 'run'].includes(action) || (action === 'run' && !args.length)) fail('RUNTIME_USAGE_INVALID');
    const env = computeEnvironment(mode);
    const compose = (...command) => run('docker', ['compose', '--project-name', project, '--env-file', '/dev/null',
      '--file', root + '/deploy/compose.production.yaml', ...command], { env });
    await compose('config', '--quiet');
    if (action === 'up') await compose('up', '--detach', '--no-build', '--wait', '--wait-timeout', '300');
    if (action === 'run') await compose('run', '--rm', '--no-deps', '-T', ...args);
  }
} catch (error) {
  if (error instanceof CommandError) process.exitCode = error.status;
  else report(error);
}
