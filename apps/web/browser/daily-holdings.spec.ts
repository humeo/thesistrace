import { fontStylesheet, serveBrandAssets } from "./brand-assets";
import { expect, test } from "@playwright/test";
import { buildProductFixture } from "./build-product-fixture";

test.beforeEach(async ({ page }) => { await serveBrandAssets(page); });
let script: string;
let styles: string;
test.beforeAll(async () => {
  ({ script, styles } = await buildProductFixture(new URL("./fixtures/daily-holdings.tsx", import.meta.url), "DailyHoldingsFixture"));
});

const unit = { unit_id: "unit_a", source_kind: "research_run", first_session: "2026-08-03", last_session: "2026-08-04", expires_at: "2026-08-11T00:00:00Z", status: "available" };
const row = { session: "2026-08-03", instrument_id: "equity:600000.SH", execution_shares: 7000, adjusted_units: "3500123456789e-9", adjusted_mark: "22992e-3", market_value_cny: "7e+4", weight: 0.7 };

test("holdings dates stay in the selected period and decimal strings display readable values", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 });
  const reads: Record<string, unknown>[] = [];
  const precise = { ...row, adjusted_units: "2459526774595267745952677459e-24", adjusted_mark: "2110284e-5", market_value_cny: "5190299999999999999999999999e-23" };
  await page.route("https://holdings.test/**", route => {
    if (new URL(route.request().url()).pathname === "/") return route.fulfill({ contentType: "text/html", body: `${fontStylesheet}<div id="root"></div>` });
    const query = route.request().postDataJSON() as Record<string, unknown>;
    reads.push(query);
    return route.fulfill({ json: query.section === "daily_holdings_status"
      ? { status: "recorded", units: [unit], next_cursor: null }
      : { status: "available", unit, rows: [precise], coverage: { session_count: 2 }, next_cursor: null } });
  });
  await page.goto("https://holdings.test/");
  await page.addStyleTag({ content: styles });
  await page.addScriptTag({ content: script });
  await page.getByRole("button", { name: "Daily holdings", exact: true }).click();
  await expect(page.getByLabel("Recorded period")).toBeVisible();
  await page.getByRole("textbox", { name: "From", exact: true }).fill("2026-08-02");
  await page.getByRole("button", { name: "Load holdings", exact: true }).click();
  await expect(page.getByRole("alert")).toHaveText("Choose a date from 2026-08-03 through 2026-08-04.");
  expect(reads).toHaveLength(1);
  await page.getByRole("textbox", { name: "From", exact: true }).fill("2026-08-03");
  await page.getByRole("textbox", { name: "Through", exact: true }).fill("2026-08-05");
  await page.getByRole("button", { name: "Load holdings", exact: true }).click();
  await expect(page.getByRole("alert")).toHaveText("Choose a date from 2026-08-03 through 2026-08-04.");
  expect(reads).toHaveLength(1);
  await page.getByRole("textbox", { name: "Through", exact: true }).fill("2026-08-04");
  await page.getByRole("button", { name: "Open start date calendar" }).click();
  const calendar = page.getByRole("dialog", { name: "Open start date calendar" });
  await expect(calendar.getByRole("button", { name: "Sunday, August 2nd, 2026", exact: true })).toBeDisabled();
  await expect(calendar.getByRole("button", { name: "Wednesday, August 5th, 2026", exact: true })).toBeDisabled();
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "Load holdings", exact: true }).click();
  await expect(page.getByRole("cell", { name: "2,459.5268", exact: true })).toBeVisible();
  await expect(page.getByRole("cell", { name: "21.1028", exact: true })).toBeVisible();
  await expect(page.getByRole("cell", { name: "51,903.00", exact: true })).toBeVisible();
  await expect(page.getByRole("cell", { name: "51,903.00", exact: true })).toHaveAttribute("title", precise.market_value_cny);
  expect(reads.at(-1)).toMatchObject({ start_session: "2026-08-03", end_session: "2026-08-04" });
});

test("holdings require explicit detail reads and preserve applied filters when paging", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 });
  const reads: Record<string, unknown>[] = [];
  await page.route("https://holdings.test/**", route => {
    if (new URL(route.request().url()).pathname === "/") return route.fulfill({ contentType: "text/html", body: `${fontStylesheet}<div id="root"></div>` });
    const query = route.request().postDataJSON() as Record<string, unknown>;
    reads.push(query);
    return route.fulfill({ json: query.section === "daily_holdings_status"
      ? { status: "recorded", units: [unit], next_cursor: null }
      : { status: "available", unit, rows: [row], coverage: { session_count: 2 }, next_cursor: query.cursor ? null : "page-2" } });
  });
  await page.goto("https://holdings.test/");
  await page.addStyleTag({ content: styles });
  await page.addScriptTag({ content: script });
  expect(reads).toHaveLength(0);
  await page.getByRole("button", { name: "Daily holdings", exact: false }).click();
  await expect(page.getByLabel("Recorded period")).toBeVisible();
  expect(reads.map(query => query.section)).toEqual(["daily_holdings_status"]);
  await page.getByRole("button", { name: "Check availability" }).click();
  await expect.poll(() => reads.length).toBe(2);
  expect(reads.every(query => query.section === "daily_holdings_status")).toBe(true);
  await page.getByLabel("From", { exact: true }).fill("2026-08-04");
  await page.getByLabel("Through", { exact: true }).fill("2026-08-03");
  await page.getByRole("button", { name: "Load holdings", exact: true }).click();
  await page.getByLabel("Instrument", { exact: true }).focus();
  await expect(page.getByText("Through must be on or after From.")).toBeVisible();
  const beforeLanguageReads = reads.length;
  await page.getByRole("button", { name: "简体中文", exact: true }).click();
  await expect(page.getByRole("alert")).toHaveText("结束日期不得早于开始日期。");
  await expect(page.getByLabel("结束", { exact: false }).first()).toHaveValue("2026-08-03");
  expect(reads).toHaveLength(beforeLanguageReads);
  await page.getByRole("button", { name: "English", exact: true }).click();

  expect(reads).toHaveLength(2);
  await page.getByRole("textbox", { name: "Through", exact: true }).fill("");
  await page.getByLabel("From", { exact: true }).fill("2026-08-03");
  await page.getByRole("button", { name: "Load holdings", exact: true }).click();
  await expect(page.getByText("70.00%", { exact: true })).toBeVisible();
  expect(reads.at(-1)?.unit_id).toBe("unit_a");
  await expect(page.getByRole("cell", { name: "7,000", exact: true })).toHaveCSS("text-align", "right");
  await page.getByLabel("From", { exact: true }).fill("2026-08-04");
  await page.getByRole("button", { name: "Next holdings page" }).click();
  await expect(page.getByRole("button", { name: "Next holdings page" })).toBeDisabled();
  expect(reads.at(-1)).toMatchObject({ cursor: "page-2", start_session: "2026-08-03" });
  await page.getByRole("button", { name: "Previous holdings page" }).click();
  await expect(page.getByText("Page 1", { exact: true })).toBeVisible();
  expect(reads.at(-1)).toMatchObject({ cursor: null, start_session: "2026-08-03" });
  await expect(page.getByRole("cell", { name: "600000.SH", exact: true })).toBeVisible();
  await expect(page.getByRole("cell", { name: "3,500.1235", exact: true })).toBeVisible();
  await expect(page.getByRole("cell", { name: "22.9920", exact: true })).toBeVisible();
  await expect(page.getByRole("cell", { name: "70,000.00", exact: true })).toBeVisible();
  const count = reads.length;
  await page.getByRole("button", { name: "Daily holdings", exact: false }).click();
  await page.getByRole("button", { name: "Daily holdings", exact: false }).click();
  await expect(page.getByText("70.00%", { exact: true })).toBeVisible();
  expect(reads).toHaveLength(count);
  await page.screenshot({ path: "../../.local/browser-tests/daily-holdings.png", fullPage: true });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("expired holdings, empty holdings and request failures remain distinct", async ({ page }) => {
  let detailReads = 0;
  await page.route("https://holdings.test/**", route => {
    if (new URL(route.request().url()).pathname === "/") return route.fulfill({ contentType: "text/html", body: `${fontStylesheet}<div id="root"></div>` });
    const query = route.request().postDataJSON() as Record<string, unknown>;
    if (query.section === "daily_holdings_status") return route.fulfill({ json: { status: "recorded", units: [unit], next_cursor: null } });
    detailReads++;
    return route.fulfill(detailReads === 1 ? { status: 503 } : { json: { status: detailReads === 2 ? "expired" : "available", unit, rows: [], coverage: { session_count: 2 }, next_cursor: detailReads === 3 ? "scan-more" : null } });
  });
  await page.goto("https://holdings.test/");
  await page.addScriptTag({ content: script });
  await page.getByRole("button", { name: "Daily holdings", exact: false }).click();
  await page.getByRole("button", { name: "Load holdings", exact: true }).click();
  await expect(page.getByRole("alert")).toBeVisible();
  await page.getByRole("button", { name: "Load holdings", exact: true }).click();
  await expect(page.getByText("These holdings have expired. Permanent results and trading events remain available.")).toBeVisible();
  await page.getByRole("button", { name: "Load holdings", exact: true }).click();
  await expect(page.getByText("No matching holdings on this page. Continue to check the remaining dates.")).toBeVisible();
  expect(detailReads).toBe(3);
  await page.getByRole("button", { name: "Next holdings page" }).click();
  await expect(page.getByText("No holdings on this page.")).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
});


test("expired holdings rerun only on request and reuse identity after a lost response", async ({ page }) => {
  const submissions: Record<string, unknown>[] = [];
  await page.route("https://holdings.test/**", route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/" || path === "/research-runs/run_new") return route.fulfill({ contentType: "text/html", body: `${fontStylesheet}<div id="root"></div>` });
    const body = route.request().postDataJSON() as Record<string, unknown>;
    if (path === "/api/research-runs") {
      submissions.push(body);
      return submissions.length === 1 ? route.abort("failed") : route.fulfill({ status: 202, json: { id: "run_new" } });
    }
    return route.fulfill({ json: { status: "recorded", units: [{ ...unit, status: "expired" }], next_cursor: null } });
  });
  await page.goto("https://holdings.test/");
  await page.addStyleTag({ content: styles });
  await page.addScriptTag({ content: script });
  await page.getByRole("button", { name: "Daily holdings", exact: false }).click();
  const rerun = page.getByRole("button", { name: "Rerun to generate holdings" });
  await expect(rerun).toBeVisible();
  expect(submissions).toHaveLength(0);
  await rerun.click();
  await expect(page.getByRole("alert")).toBeVisible();
  expect(submissions).toHaveLength(1);
  expect(submissions[0]).toMatchObject({ folder_id: "folder_default", rerun_source: { kind: "research_run", run_id: "run_holdings" } });
  await rerun.click();
  await expect(page).toHaveURL("https://holdings.test/research-runs/run_new");
  expect(submissions).toHaveLength(2);
  expect(submissions[1]).toEqual(submissions[0]);
});

test("Track rerun pins the checkpoint and investigates the selected period from research start", async ({ page }) => {
  let submitted: Record<string, unknown> | null = null;
  await page.route("https://holdings.test/**", route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/" || path === "/research-runs/run_track_rerun") return route.fulfill({ contentType: "text/html", body: `${fontStylesheet}<div id="root"></div>` });
    if (path === "/api/research-runs") {
      submitted = route.request().postDataJSON() as Record<string, unknown>;
      return route.fulfill({ status: 202, json: { id: "run_track_rerun" } });
    }
    return route.fulfill({ json: { status: "recorded", units: [{ ...unit, status: "expired", source_kind: "daily_track" }], next_cursor: null } });
  });
  await page.goto("https://holdings.test/?track");
  await page.addStyleTag({ content: styles });
  await page.addScriptTag({ content: script });
  await expect(page.getByRole("link", { name: "Source Research Run" })).toHaveAttribute("href", "/research-runs/run_original");
  await page.getByRole("button", { name: "Daily holdings", exact: false }).click();
  await expect(page.getByText("Runs from the original research start through 2026-08-04.", { exact: false })).toBeVisible();
  expect(submitted).toBeNull();
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.screenshot({ path: "../../.local/browser-tests/expired-holdings-rerun.png", fullPage: true });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.getByRole("button", { name: "Rerun to generate holdings" }).click();
  await expect(page).toHaveURL("https://holdings.test/research-runs/run_track_rerun");
  expect(submitted).toMatchObject({ rerun_source: {
    kind: "daily_track", track_id: "track_holdings", checkpoint_manifest_sha256: "a".repeat(64), through_session: "2026-08-04",
  } });
});
