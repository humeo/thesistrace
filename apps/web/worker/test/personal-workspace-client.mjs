import { fileURLToPath } from "node:url";
import { createTestHarness } from "wrangler";
import { workspaceClient } from "./workspace-client.mjs";

export async function personalWorkspaceClient(t,{simulateStreaming=true}={}) {
  const root = fileURLToPath(new URL("../../",import.meta.url));
  const harness = createTestHarness({root,workers:[{config:{
    name:"pi-workspace-acceptance",main:"worker/test/pi-worker-fixture.mjs",compatibility_date:"2026-11-19",
    vars:{SIMULATE_STREAMING:simulateStreaming},compatibility_flags:["nodejs_compat"],durable_objects:{bindings:[{name:"WORKSPACES",class_name:"TestWorkspace"},{name:"RESTORE_COORDINATOR",class_name:"RestoreCoordinator"}]},
    d1_databases:[{binding:"DB",database_name:"research"}],r2_buckets:[{binding:"REPORTS",bucket_name:"research"},{binding:"RECOVERY",bucket_name:"research-recovery"}],
    migrations:[{tag:"v1",new_sqlite_classes:["TestWorkspace","RestoreCoordinator"]}],
  }}]});
  await harness.listen();
  t.after(() => harness.close());
  const runtime = harness.getWorker();
  return {runtime,...await workspaceClient(t,await runtime.getEnv())};
}
