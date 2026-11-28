import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { test } from "node:test";
import { chromium, expect } from "@playwright/test";
import { createTestHarness } from "wrangler";

test("a signed-out visitor carries the selected report to the Gateway sign-in page", async t => {
  const gateway = createTestHarness({
    workers: [{
      configPath: new URL("../../wrangler.jsonc", import.meta.url),
      vars: { WORKOS_CLIENT_ID: "client_fixture", THESISTRACE_PUBLIC_ORIGIN: "http://localhost" },
      secrets: { WORKOS_API_KEY: "sk_test", WORKOS_COOKIE_PASSWORD: randomUUID() },
    }],
  });
  t.after(() => gateway.close());
  const { url } = await gateway.listen();
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const response = await page.goto(new URL("/daily-tracks?track=T1&report=R2", url).href);
  assert.equal(response.status(), 200);
  await page.getByRole("link", { name: /sign in|log in|登录/i }).click();
  await expect(page.getByRole("textbox", { name: /email|邮箱/i })).toBeVisible();
  const destination = new URL(page.url());
  assert.equal(destination.pathname, "/auth/login");
  assert.deepEqual(Object.fromEntries(destination.searchParams), {
    page: "daily-tracks", track: "T1", report: "R2",
  });
  const protectedData = await page.request.get(new URL("/api/data", url).href);
  assert.equal(protectedData.status(), 401);
});
