import { execFile } from "node:child_process";
import { copyFile, mkdir, mkdtemp, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { getPlatformProxy } from "wrangler";
import { workspaceClient } from "./workspace-client.mjs";

const source = fileURLToPath(new URL("../../migrations/", import.meta.url));
const cli = fileURLToPath(new URL("../../node_modules/wrangler/bin/wrangler.js", import.meta.url));

export async function retainedWorkspaceClient(t, importPackage, checkPreviousVersion) {
  const dir = await mkdtemp(join(tmpdir(), "retained-release-"));
  const config = join(dir, "wrangler.json");
  const state = join(dir, ".wrangler/state");
  const proxy = () => getPlatformProxy({ configPath: config, persist: { path: join(state, "v3") }, remoteBindings: false });
  let current;
  t.after(async () => {
    try {
      await current?.dispose();
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });
  await writeFile(config, JSON.stringify({
    name: "retained-release",
    compatibility_date: "2026-11-19",
    d1_databases: [{
      binding: "DB", database_name: "retained-release", database_id: "00000000-0000-4000-a000-000000000001",
      migrations_dir: checkPreviousVersion ? "migrations" : source,
    }],
    r2_buckets: [
      { binding: "REPORTS", bucket_name: "retained-reports" },
      { binding: "RECOVERY", bucket_name: "retained-recovery" },
    ],
  }));
  const apply = () => promisify(execFile)(process.execPath, [
    cli, "d1", "migrations", "apply", "DB", "--local", "--config", config, "--persist-to", state,
  ], { cwd: dir, env: { ...process.env, CI: "true", WRANGLER_SEND_METRICS: "false" } });
  if (checkPreviousVersion) {
    const migrations = join(dir, "migrations");
    await mkdir(migrations);
    const versions = (await readdir(source)).filter(name => name.endsWith(".sql")).sort();
    const install = name => copyFile(join(source, name), join(migrations, name));
    for (const version of versions.slice(0, -1)) await install(version);
    await apply();
    const previous = await proxy();
    try {
      await checkPreviousVersion(previous.env.DB);
    } finally {
      await previous.dispose();
    }
    await install(versions.at(-1));
  }
  await apply();
  current = await proxy();
  return workspaceClient(t, current.env, importPackage);
}
