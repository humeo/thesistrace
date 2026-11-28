import assert from 'node:assert/strict';
import { readFileSync, writeFileSync } from 'node:fs';
import { captureEvidence, captureLogs, scanCanaries } from '../evidence.mjs';

export async function imageQualification(run) {
  // The mounted production_mcp_image_api.py harness owns this test-only identity.
  const mcpResource = 'https://core.test/mcp';
  run.smoke_state = "/smoke-evidence/image-smoke-state.json";
  run.bootstrap_replay = "/smoke-evidence/tushare-financial-product-full-replay.json";
  await run.phase("image-smoke-images", () => run.buildImages());
  await run.phase("image-python-strategy", () => run.composeRun([
    "initialize", "python", "/smoke/tests/production_python_strategy.py",
  ], {stdoutFile: run.evidence_dir + "/python-strategy.json", stderrFile: run.evidence_dir + "/python-strategy.stderr.log"}));
  run.backend_image = run.project_name + "-initialize";
  run.image_revision = (await run.exec("docker", ["image", "inspect", run.backend_image, "--format", "{{.Id}}"], {capture: true})).trim();
  await run.phase("image-smoke-fresh-named-volume-mount", () => run.composeRun(["--entrypoint", "/bin/true", "batch-research-worker"], {base: true}));
  await run.phase("image-smoke-worker-capacity-rejection", () => run.check("verify_worker_capacity_rejection", []));
  await run.phase("image-smoke-research-child-cgroup-oom", () => run.check("verify_research_child_cgroup_oom_detection", []));
  await run.phase("image-smoke-infrastructure", () => run.compose(["up", "--detach", "--no-build", "--wait", "--wait-timeout", "300", "postgres", "rustfs"]));
  await run.phase("image-smoke-rustfs-s3-ready", () => run.waitForS3(true));
  await run.phase("image-smoke-initializers", () => run.compose(["up", "--detach", "--no-build", "initialize", "auth-initialize"]));
  await run.phase("image-smoke-initialization", () => run.compose(["wait", "initialize", "auth-initialize"]));
  await run.phase("image-publication-maintenance-full-page", () => run.composeRun([
    "publication-maintenance-worker", "python", "-c",
    readFileSync(`${run.repo_root}/tests/production_publication_maintenance.py`, 'utf8'),
  ], {stdoutFile: `${run.evidence_dir}/publication-full-page.json`, stderrFile: `${run.evidence_dir}/publication-full-page.stderr.log`}));
  await run.phase("image-smoke-bootstrap-replay", () => run.composeRun(["initialize", "python", "/smoke/tests/e2e/support/prepare_image_smoke_bootstrap_replay.py", "--input", "/smoke/tests/fixtures/tushare-financial-product-replay.json", "--output", run.bootstrap_replay]));
  await run.phase("image-smoke-operator-bootstrap", () => run.composeRun(["initialize", "thesistrace-data-operator", "bootstrap", "--idempotency-key", "financial-release-bootstrap", "--as-of", "2026-08-05T18:00:00+08:00", "--start-date", "2010-01-04", "--replay", run.bootstrap_replay]));
  await run.phase("image-smoke-prepare-data", () => run.composeRun(["initialize", "python", "/smoke/tests/e2e/support/prepare_image_smoke_data.py"]));
  await run.phase("image-smoke-mcp-preflight", () => run.check("run_mcp_image_smoke", ["preflight"], {stdoutFile: run.evidence_dir + "/mcp-preflight.json", stderrFile: run.evidence_dir + "/mcp-preflight.stderr.log"}));
  await run.phase("image-smoke-application", () => run.compose(["up", "--detach", "--no-build", "--wait", "--wait-timeout", "300", "auth", "agent", "api", "web"]));
  run.postgres_port = await run.mappedPort("postgres", "5432");
  run.s3_port = await run.mappedPort("rustfs", "9000");
  await run.phase("image-smoke-auth-session", () => run.provisionAuth());
  await run.phase("image-smoke-health", () => run.check("verify_image_health", ["initial"]));
  await run.phase("image-smoke-caddy-single-origin", () => run.check("verify_caddy_single_origin", [mcpResource]));
  await run.phase("image-smoke-caddy-backend-independence", () => run.check("verify_caddy_backend_independence", [mcpResource]));
  await run.phase("image-smoke-postgresql-readiness", () => run.check("verify_service_readiness_outage", ["postgres", "postgresql"]));
  await run.phase("image-smoke-rustfs-readiness", () => run.check("verify_service_readiness_outage", ["rustfs", "rustfs"]));
  await run.phase("image-smoke-auth-readiness", () => run.check("verify_service_readiness_outage", ["auth", "auth"]));
  await run.phase("image-smoke-dataset-readiness", () => run.check("verify_dataset_readiness_outage", []));
  await run.phase("image-smoke-operator-fixture", () => run.host(["uv", "run", "python", "apps/core/tests/acceptance/qualify_operator_image_smoke.py", "provision", run.operator_sessions_file], {stdoutFile: run.evidence_dir + "/operator-provision.json", stderrFile: run.evidence_dir + "/operator-provision.stderr.log"}));
  await run.phase("image-smoke-operator-access", () => run.composeRun(["-e", "THESISTRACE_TEST_API_ORIGIN=http://api:8100", "-e", "THESISTRACE_TEST_WEB_ORIGIN=http://web:" + run.caddy_port, "-e", "THESISTRACE_TEST_OPERATOR_SESSION_FILE=/smoke-secrets/operator-sessions.json", "-e", "THESISTRACE_TEST_SMOKE_STATE=" + run.smoke_state, "initialize", "python", "/smoke/tests/production_image_smoke.py", "operator-access"], {stdoutFile: run.evidence_dir + "/operator-access.json", stderrFile: run.evidence_dir + "/operator-access.stderr.log"}));
  await run.phase("image-smoke-operator-transfer", () => run.host(["uv", "run", "python", "apps/core/tests/acceptance/qualify_operator_image_smoke.py", "transfer", run.operator_sessions_file], {stdoutFile: run.evidence_dir + "/operator-transfer.json", stderrFile: run.evidence_dir + "/operator-transfer.stderr.log"}));
  await run.phase("image-smoke-operator-transferred", () => run.composeRun(["-e", "THESISTRACE_TEST_API_ORIGIN=http://api:8100", "-e", "THESISTRACE_TEST_WEB_ORIGIN=http://web:" + run.caddy_port, "-e", "THESISTRACE_TEST_OPERATOR_SESSION_FILE=/smoke-secrets/operator-sessions.json", "-e", "THESISTRACE_TEST_SMOKE_STATE=" + run.smoke_state, "initialize", "python", "/smoke/tests/production_image_smoke.py", "operator-transferred"], {stdoutFile: run.evidence_dir + "/operator-transferred.json", stderrFile: run.evidence_dir + "/operator-transferred.stderr.log"}));
  const workers = ["batch-research-worker", "tracking-worker", "publication-maintenance-worker"];
  const start = (...services) => run.compose([
    "up", "--detach", "--no-build", "--wait", "--wait-timeout", "120", ...services,
  ]);
  await run.phase("image-smoke-workers", () => start(...workers));
  await run.phase("image-smoke-tushare-secret-scope", () => run.check("verify_tushare_secret_scope", []));
  // Exercise the published batch under the transferred operator identity.
  await run.phase("image-smoke-research-operator-session", async () => {
    const sessions = JSON.parse(readFileSync(run.operator_sessions_file, 'utf8'));
    writeFileSync(run.auth_session_file, JSON.stringify(sessions.successor_operator), { mode: 0o600 });
  });
  run.network_internal = (await run.exec("docker", ["network", "inspect", run.project_name + "_default", "--format", "{{.Internal}}"], {capture: true})).trim();
  assert.equal(run.network_internal, "true");
  writeFileSync(run.evidence_dir + "/network.txt", "internal=" + run.network_internal + "\n");
  await run.compose(["images", "--format", "json"], {stdoutFile: run.evidence_dir + "/images.jsonl"});
  await run.compose(["ps", "--all"], {stdoutFile: run.evidence_dir + "/compose-ps-before-restart.txt"});
  function verifyState(phase) {
    return run.phase("image-smoke-" + phase, () => run.composeRun([
      "-e", "THESISTRACE_TEST_API_ORIGIN=http://api:8100",
      "-e", "THESISTRACE_TEST_WEB_ORIGIN=http://web:" + run.caddy_port,
      "-e", "THESISTRACE_TEST_SMOKE_STATE=" + run.smoke_state,
      "initialize", "python", "/smoke/tests/production_image_smoke.py", phase,
    ], {
      stdoutFile: run.evidence_dir + "/smoke-" + phase + ".json",
      stderrFile: run.evidence_dir + "/smoke-" + phase + ".stderr.log",
    }));
  }

  await verifyState("before");
  await run.phase("image-smoke-worker-logs", () => captureLogs(run, ["worker-events.jsonl"]));
  await run.phase("image-smoke-gateway-assets", () => run.host(["pnpm", "--dir", "apps/web", "build"]));
  await run.phase("image-smoke-compute-recovery", () => run.host([
    "node", "--test", "--test-concurrency=1", "--test-reporter=tap",
    "apps/web/worker/test/cloud-dataset.integration.mjs",
    "apps/web/worker/test/lease-publication.integration.mjs",
    "apps/web/worker/test/forward-recovery.integration.mjs",
  ], {
    env: { THESISTRACE_TEST_COMPUTE_IMAGE: run.project_name + "-research-worker" },
    stdoutFile: run.evidence_dir + "/compute-recovery.tap",
    stderrFile: run.evidence_dir + "/compute-recovery.stderr.log",
  }));
  await run.phase("image-smoke-application-stop", () => run.compose(["stop", "api", ...workers]));
  await run.phase("image-smoke-storage-restart", () => run.compose(["restart", "postgres", "rustfs"]));
  await run.phase("image-smoke-reopen", () => start("api", ...workers));
  await verifyState("persisted");
  await run.phase("image-smoke-service-logs", () => captureLogs(run, [
    "api-events.jsonl", "caddy-events.jsonl", "auth-events.jsonl",
  ]));
  await run.phase("image-smoke-product-state-reset", () => run.resetProductState());
  await run.phase("image-smoke-reset-api", () => start("auth", "agent", "api"));
  await run.phase("image-smoke-reset-auth-session", async () => {
    await run.updatePorts("postgres", "rustfs");
    await run.provisionAuth();
  });
  await verifyState("reset");
  await run.compose(["ps", "--all"], {stdoutFile: run.evidence_dir + "/compose-ps-after-restart.txt"});
  await run.phase("image-smoke-bounded-evidence", () => captureEvidence(run));
  await verifyState("observability");
  await run.phase("image-smoke-mcp-http-before", () => run.check("run_mcp_image_smoke", ["http-before"], {stdoutFile: run.evidence_dir + "/mcp-http-before.json", stderrFile: run.evidence_dir + "/mcp-http-before.stderr.log"}));
  await run.phase("image-smoke-mcp-api-stop", () => run.compose(["stop", "--timeout", "30", "api"]));
  await run.phase("image-smoke-mcp-api-stopped", () => run.check("capture_stopped_api_state", []));
  await run.phase("image-smoke-mcp-api-reopen", () => run.compose(["up", "--detach", "--no-build", "--wait", "--wait-timeout", "120", "api"]));
  await run.phase("image-smoke-mcp-workers", () => start(...workers));
  await run.phase("image-smoke-mcp-http-after", () => run.check("run_mcp_image_smoke", ["http-after"], {stdoutFile: run.evidence_dir + "/mcp-http-after.json", stderrFile: run.evidence_dir + "/mcp-http-after.stderr.log"}));
  await run.phase("image-smoke-mcp-stdio", () => run.check("run_mcp_image_smoke", ["stdio"], {stdoutFile: run.evidence_dir + "/mcp-stdio.json", stderrFile: run.evidence_dir + "/mcp-stdio.stderr.log"}));
  await run.phase("image-smoke-mcp-api-logs", () => captureLogs(run, ["api-events.jsonl"]));
  await run.phase("image-smoke-mcp-evidence", () => run.check("run_mcp_image_smoke", ["evidence"], {stdoutFile: run.evidence_dir + "/mcp-image-evidence.json", stderrFile: run.evidence_dir + "/mcp-image-evidence.stderr.log"}));
  await run.phase("image-smoke-final-evidence", () => captureEvidence(run));
  await run.phase("image-smoke-final-secret-scan", () => scanCanaries(run));
}
