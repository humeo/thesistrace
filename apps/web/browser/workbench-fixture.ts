import { expect, test as base } from "@playwright/test";
import { build } from "vite";
import { fileURLToPath } from "node:url";
import { serveBrandAssets } from "./brand-assets";
// Use the actual entry point: route changes, Auth boundary and CSS are production code.
// Only HTTP facts are fixtures. Each Playwright context owns its mutable state.
export const test = base.extend<{ workbench: void }, { bundle: Map<string, { body: string | Buffer; contentType: string; modules: string[] }> }>({
  baseURL: "https://workbench.fixture",
  bundle: [async ({}, use) => {
    const result = await build({
      root: fileURLToPath(new URL("../", import.meta.url)),
      configFile: fileURLToPath(new URL("../vite.config.ts", import.meta.url)),
      logLevel: "error", build: { write: false },
    });
    if ("on" in result) throw new Error("one-off product build required");
    const output = (Array.isArray(result) ? result : [result]).flatMap(item => item.output);
    const files = new Map(output.map(item => [item.fileName, {
      body: item.type === "chunk" ? item.code : typeof item.source === "string" ? item.source : Buffer.from(item.source),
      contentType: item.fileName.endsWith(".js") ? "text/javascript" : item.fileName.endsWith(".css") ? "text/css" : "text/html",
      modules: item.type === "chunk" ? Object.entries(item.modules).filter(([, module]) => module.renderedLength > 0).map(([id]) => id) : [],
    }]));
    if (!files.has("index.html")) throw new Error("product HTML entry missing");
    await use(files);
  }, { scope: "worker", timeout: 60_000 }],
  workbench: [async ({ page, context, bundle }, use) => {
    const unexpected: string[] = [];
    page.on("pageerror", error => unexpected.push(error.message));
    await context.route("https://workbench.fixture/**", async route => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      const asset = bundle.get(path.slice(1));
      if (asset) return route.fulfill({ body: asset.body, contentType: asset.contentType });
      if (request.resourceType() === "document") return route.fulfill({ body: bundle.get("index.html")!.body, contentType: "text/html" });
      unexpected.push(`${request.method()} ${path}`);
      await route.fulfill({ status: 500, json: { code: "UNEXPECTED_FIXTURE_REQUEST" } });
    });
    await serveBrandAssets(page);
    await use();
    expect(unexpected).toEqual([]);
  }, { auto: true }],
});
export { expect };
