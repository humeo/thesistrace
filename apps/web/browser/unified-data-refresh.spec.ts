import { expect, test } from "@playwright/test";
import { buildProductFixture } from "./build-product-fixture";

let fixture: Awaited<ReturnType<typeof buildProductFixture>>;
test.beforeAll(async () => {
  test.setTimeout(90_000);
  fixture = await buildProductFixture(new URL("./fixtures/unified-data-refresh.tsx", import.meta.url), "UnifiedRefreshFixture");
});

test("one date drives the complete refresh and failed preparation can be retried", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.route("http://127.0.0.1:5179/**", route => route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' }));
  const operations: { idempotency_key: string; as_of: string; status: string; data_ref: string | null; failure_code: string | null;
    stages: Record<string, { phase: string; status: string; observation_through_session: string }> }[] = [];
  await page.route("**/api/operator/data/**", async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (path === "/api/operator/data/status") return route.fulfill({json: {head: {data_ref: operations[0]?.data_ref}, operations, next_cursor: null}});
    const body = request.postDataJSON();
    const retry = path.endsWith("/retry");
    const original = operations[0];
    if (retry) {
      expect(body.source_idempotency_key).toBe(original.idempotency_key);
      expect(body.target).toBe(original.as_of);
      expect(body.new_idempotency_key).not.toBe(original.idempotency_key);
    }
    const row = {idempotency_key: retry ? body.new_idempotency_key : body.idempotency_key,
      as_of: retry ? body.target : body.as_of, status: retry ? "succeeded" : "failed",
      data_ref: retry ? "data-retry" : null, failure_code: retry ? null : "FINANCIAL_FAILED",
      stages: Object.fromEntries((retry ? ["market","financial","industry"] : ["market","financial"]).map(family =>
        [family,{phase: family, status: family === "financial" && !retry ? "failed" : "succeeded", observation_through_session: "2026-08-14"}]))};
    operations.unshift(row);
    return route.fulfill({status: 202, json: row});
  });
  await page.goto("http://127.0.0.1:5179/");
  await page.addStyleTag({ content: fixture.styles });
  await page.addScriptTag({ content: fixture.script });
  await expect(page.getByRole("textbox")).toHaveCount(1);
  await page.getByRole("textbox", { name: "As-of", exact: true }).fill("2026-08-14");
  await page.getByRole("button", { name: "Review Refresh", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Refresh all data?" });
  await expect(dialog).toContainText("2026-08-14T18:00:00+08:00");
  await dialog.getByRole("button", { name: "Submit Refresh", exact: true }).click();
  const failed = page.getByRole("article").filter({has: page.getByText("failed",{exact:true})});
  await expect(failed.getByRole("status")).toHaveText("failed");
  await expect(failed).toContainText("FINANCIAL_FAILED");
  await expect(failed).toContainText("financial · failed");
  await failed.getByRole("button",{name: "Retry", exact: true}).click();
  const published = page.getByRole("article").filter({has: page.getByText("succeeded",{exact:true})});
  await expect(published.getByRole("status")).toHaveText("succeeded");
  await expect(published).toContainText("industry · succeeded");
  await expect(published).toContainText("data-retry");
  await expect(page.getByRole("article")).toHaveCount(2);
});
