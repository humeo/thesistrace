export async function integration(run) {
  await run.phase('integration-infrastructure', () => run.compose(['up', '--detach', '--wait', '--wait-timeout', '300', 'postgres', 'rustfs', 'resend-fake']));
  await run.updatePorts('rustfs');
  await run.phase('integration-rustfs-s3-ready', () => run.waitForS3());
  await run.phase('integration-auth-initialization', () => run.compose(['up', '--detach', 'auth-initialize']));
  await run.phase('integration-auth-initializer-exit', () => run.compose(['wait', 'auth-initialize']));
  await run.phase('integration-auth', () => run.compose(['up', '--detach', '--wait', '--wait-timeout', '120', 'auth']));
  await run.updatePorts('postgres', 'rustfs', 'auth', 'resend-fake');
  run.auth_internal_origin = `http://127.0.0.1:${run.auth_port}`;
  run.resend_test_origin = `http://127.0.0.1:${run.resend_port}`;
  run.record(Object.fromEntries(['postgres_port', 's3_port', 'auth_port', 'resend_port'].map(key => [key, run[key]])));
  await run.phase('integration-initialization', () => run.host(['uv', 'run', 'thesistrace-initialize']));
  const pytest = ['uv', 'run', 'pytest', '-c', `${run.repo_root}/apps/core/pyproject.toml`, '--rootdir', run.repo_root, '-q'];
  // Bound the whole suite separately from the default infrastructure phase budget.
  await run.phase('integration-pytest', () => run.host([...pytest, 'apps/core/tests/integration', 'apps/core/tests/acceptance', '-m', 'not database_restart and not dependency_restart and not real_codex', `--junitxml=${run.pytest_report}`]), { timeoutMs: 60 * 60 * 1000 });
  for (const [phase, marker, report] of [
    ['database-restart', 'database_restart', run.database_restart_report],
    ['rustfs-restart', 'dependency_restart', run.dependency_restart_report],
  ]) {
    await run.updatePorts('postgres', 'rustfs');
    await run.phase(`integration-${phase}`, () => run.host([
      ...pytest, 'apps/core/tests/acceptance', '-m', marker, `--junitxml=${report}`,
    ], { env: { THESISTRACE_DATABASE_RESTART_PHASE: '1' } }));
  }
}
