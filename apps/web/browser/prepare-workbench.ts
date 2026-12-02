import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "vite";

export default async function prepareWorkbench() {
  const directory = await mkdtemp(join(tmpdir(), "thesistrace-playwright-workbench-"));
  const cleanup = () => rm(directory, { recursive: true, force: true });
  try {
    const result = await build({
      root: fileURLToPath(new URL("../", import.meta.url)),
      configFile: fileURLToPath(new URL("../vite.config.ts", import.meta.url)),
      logLevel: "error",
      build: { outDir: directory, copyPublicDir: false },
    });
    if ("on" in result) throw new Error("one-off product build required");
    const files = (Array.isArray(result) ? result : [result]).flatMap(item => item.output).map(item => ({
      name: item.fileName,
      modules: item.type === "chunk"
        ? Object.entries(item.modules).filter(([, module]) => module.renderedLength > 0).map(([id]) => id)
        : [],
    }));
    if (!files.some(file => file.name === "index.html")) throw new Error("product HTML entry missing");
    await writeFile(join(directory, "fixture-files.json"), JSON.stringify(files));
    process.env.THESISTRACE_PLAYWRIGHT_WORKBENCH_DIR = directory;
    return cleanup;
  } catch (error) {
    await cleanup();
    throw error;
  }
}
