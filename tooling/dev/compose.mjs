import { configurationFile, loadConfiguration, root } from '../config/configuration.mjs';
import { run } from '../process.mjs';

export function projectName(mode) {
  return { development: 'thesistrace-dev', production: 'thesistrace-compute', qualification: 'thesistrace-qualification-compute' }[mode];
}

export function deployment(mode) {
  const env = loadConfiguration({ file: configurationFile(mode), mode });
  const project = projectName(mode);
  return (...command) => {
    const options = typeof command.at(-1) === 'object' ? command.pop() : {};
    return run('docker', ['compose', '--project-name', project, '--env-file', '/dev/null',
      ...(mode === 'development' ? ['--file', `${root}/deploy/compose.yaml`, '--file', `${root}/deploy/compose.dev.yaml`] : ['--file', `${root}/deploy/compose.production.yaml`]), ...command], { ...options, env });
  };
}
