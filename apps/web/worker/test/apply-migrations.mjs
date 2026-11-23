import { readFile, readdir } from "node:fs/promises";
import { unstable_splitSqlQuery } from "wrangler";

const directory = new URL("../../migrations/", import.meta.url);
export async function applyMigrations(db) {
  for (const file of (await readdir(directory)).filter(name => name.endsWith(".sql")).sort()) {
    const ddl = await readFile(new URL(file, directory), "utf8");
    const statements = unstable_splitSqlQuery(ddl);
    await db.batch(statements.map(s => db.prepare(s)));
  }
}
