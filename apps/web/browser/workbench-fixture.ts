import { expect, test as base } from "@playwright/test";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { serveBrandAssets } from "./brand-assets";
// Use the actual entry point: route changes, Auth boundary and CSS are production code.
// Only HTTP facts are fixtures. Each Playwright context owns its mutable state.
export const productTest = base.extend<object, { bundle: Map<string, { body: Buffer; contentType: string; modules: string[] }> }>({
  bundle: [async ({}, use) => {
    const directory = process.env.THESISTRACE_PLAYWRIGHT_WORKBENCH_DIR;
    if (!directory) throw new Error("Playwright workbench build is missing");
    const manifest: { name: string; modules: string[] }[] =
      JSON.parse(await readFile(join(directory, "fixture-files.json"), "utf8"));
    const files = new Map(await Promise.all(manifest.map(async ({name, modules}) => [name, {
      body: await readFile(join(directory, name)),
      contentType: name.endsWith(".js") ? "text/javascript" : name.endsWith(".css") ? "text/css" : "text/html",
      modules,
    }] as const)));
    await use(files);
  }, { scope: "worker" }],
});

export const test = productTest.extend<{ workbench: void }>({
  baseURL: "https://workbench.fixture",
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
