import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { expect, test } from "@playwright/test";
import { build } from "vite";
import { fontStylesheet, serveBrandAssets } from "./brand-assets";

let script: string;
const styles = readFileSync(new URL("../src/styles.css", import.meta.url), "utf8");

for (const width of [1280, 390]) {
  test(`fees remain editable, validate beside the field and submit exactly at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 964 });
    const submissions: Record<string, unknown>[] = [];
    await page.route("https://exposure.test/**", route => {
      const path = new URL(route.request().url()).pathname;
      if (path === "/api/alpha/diagnostics") return route.fulfill({ json: { valid: true, diagnostics: [] } });
      if (path === "/api/research-runs") {
        submissions.push(route.request().postDataJSON());
        return route.fulfill({ status: 202, json: { id: "run_costs" } });
      }
      return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    });
    const mount = async () => {
      await page.goto("https://exposure.test/");
      await page.addStyleTag({ content: styles });
      await page.addScriptTag({ content: script });
    };
    await mount();
    await page.getByRole("button", { name: "Run settings", exact: true }).click();
    const slippage = page.getByLabel("Price slippage (basis points)", { exact: true });
    await expect(slippage).toHaveValue("0");
    await expect(page.getByLabel("Buy/sell commission rate", { exact: true })).toHaveValue("0.0003");
    await expect(page.getByLabel("Minimum commission per child order (CNY)", { exact: true })).toHaveValue("5");
    await slippage.fill("10000");
    await page.getByRole("button", { name: "Run settings", exact: true }).click();
    await page.getByRole("button", { name: "Run backtest", exact: true }).click();
    await expect(slippage).toBeFocused();
    await expect(slippage).toHaveAttribute("aria-invalid", "true");
    await expect(page.locator("#cost-slippage_bps-error")).toContainText("below 10,000");
    expect(submissions).toHaveLength(0);
    await slippage.fill("15");
    await page.getByLabel("Minimum commission per child order (CNY)", { exact: true }).fill("2");
    await mount();
    await page.getByLabel("Strategy mode", { exact: true }).selectOption("direct");
    await page.getByRole("button", { name: "Run settings", exact: true }).click();
    await expect(slippage).toHaveValue("15");
    await expect(page.getByLabel("Minimum commission per child order (CNY)", { exact: true })).toHaveValue("2");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: `../../.local/browser-tests/simulation-costs-${width}.png`, fullPage: true });
    await page.getByRole("button", { name: "Run backtest", exact: true }).click();
    await expect.poll(() => submissions.length).toBe(1);
    expect(submissions[0]).toMatchObject({ strategy_mode: "direct", costs: {
      commission_rate_all_in: "0.0003", commission_min_cny: "2", stamp_duty_sell_rate: "0.0005",
      transfer_fee_rate: "0.00001", slippage_bps: "15",
    } });
  });
}

for (const width of [1280, 390]) {
  test(`Framework modules retain independent drafts and locate errors at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 964 });
    const checks: Record<string, unknown>[] = [];
    const submissions: Record<string, unknown>[] = [];
    await page.route("https://exposure.test/**", route => {
      const path = new URL(route.request().url()).pathname;
      if (path === "/api/alpha/diagnostics") return route.fulfill({ json: { valid: true, diagnostics: [] } });
      if (path === "/api/research/diagnostics") {
        checks.push(route.request().postDataJSON());
        return route.fulfill({ json: checks.length === 1 ? {
          valid: false, issues: [{ code: "STRATEGY_PROGRAM_INVALID", field: "modules.portfolio_construction.program.source",
            message: "portfolio_construction, line 1: SyntaxError: invalid syntax", severity: "error", range: null,
            details: { kind: "strategy_program", error_type: "SyntaxError", line: 1 } }],
        } : { valid: true, issues: [] } });
      }
      if (path === "/api/research-runs") {
        submissions.push(route.request().postDataJSON());
        return route.fulfill({ status: 202, json: { id: "run_framework" } });
      }
      return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    });
    const mount = async () => {
      await page.goto("https://exposure.test/");
      await page.addStyleTag({ content: styles });
      await page.addScriptTag({ content: script });
    };
    await mount();
    await page.getByRole("combobox", { name: "Alpha / Signals module", exact: true }).selectOption("python");
    await page.getByRole("combobox", { name: "Portfolio Construction module", exact: true }).selectOption("python");
    const alpha = page.getByRole("region", { name: "Alpha / Signals module", exact: true });
    const portfolio = page.getByRole("region", { name: "Portfolio Construction module", exact: true });
    await expect(alpha.getByLabel("Python source", { exact: true })).toContainText("momentum_signals");
    await expect(portfolio.getByLabel("Python source", { exact: true })).toContainText("better_signal_candidate");
    await expect(page.getByLabel("Alpha formula", { exact: true })).toHaveCount(0);
    await expect(page.getByLabel("Holdings count", { exact: true })).toHaveCount(0);
    await portfolio.getByLabel("Parameters (JSON)", { exact: true }).fill("{");
    await page.getByRole("button", { name: "Run backtest", exact: true }).click();
    await expect(portfolio.getByLabel("Parameters (JSON)", { exact: true })).toBeFocused();
    expect(submissions).toHaveLength(0);
    await mount();
    await expect(portfolio.getByLabel("Parameters (JSON)", { exact: true })).toHaveValue("{");
    await portfolio.getByLabel("Parameters (JSON)", { exact: true }).fill('{"improvement": 0.04}');
    await page.getByRole("button", { name: "Check configuration" }).click();
    await expect(portfolio.locator("#portfolio_construction-python-source-error")).toContainText("line 1");
    await expect(alpha.getByLabel("Python source", { exact: true })).not.toHaveAttribute("aria-invalid", "true");
    await portfolio.getByLabel("Python source", { exact: true }).fill("def decide(context, state, parameters):\n    return {'output': None, 'state': state}\n");
    await page.getByRole("button", { name: "Check configuration" }).click();
    await expect(page.getByText("Configuration is valid.", { exact: false })).toBeVisible();
    expect(checks[1]).toMatchObject({ strategy_mode: "framework", modules: {
      alpha: { kind: "python", program: { data_requirements: { field_ids: ["price.close.adjusted"], history_sessions: 6 } } },
      portfolio_construction: { kind: "python", program: { parameters: { improvement: 0.04 } } },
      universe_selection: "dataset_universe/v1", risk_management: "no_risk/v1",
    } });
    for (const field of ["formula", "neutralization", "holdings_count", "selection_every_sessions", "exposure_expression", "program"]) {
      expect(checks[1]).not.toHaveProperty(field);
    }
    await portfolio.getByRole("button", { name: "Browse fields" }).click();
    await expect(page.getByRole("searchbox", { name: "Search fields" })).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(portfolio.getByRole("button", { name: "Browse fields" })).toBeFocused();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: `../../.local/browser-tests/framework-authoring-${width}.png`, fullPage: true });
    await page.getByRole("button", { name: "Run backtest", exact: true }).click();
    await expect.poll(() => submissions.length).toBe(1);
    expect(submissions[0]).toMatchObject(checks[1]);
  });
}

for (const width of [1280, 390]) {
  test(`Direct Python remains editable, validates and submits one active definition at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 964 });
    const checks: Record<string, unknown>[] = [];
    const submissions: Record<string, unknown>[] = [];
    await page.route("https://exposure.test/**", route => {
      const path = new URL(route.request().url()).pathname;
      if (path === "/api/alpha/diagnostics") return route.fulfill({ json: { valid: true, diagnostics: [] } });
      if (path === "/api/research/diagnostics") {
        checks.push(route.request().postDataJSON());
        return route.fulfill({ json: checks.length === 1 ? {
          valid: false, issues: [{ code: "STRATEGY_PROGRAM_INVALID", field: "program.source",
            message: "program abcdef123456, line 1: SyntaxError: invalid syntax", severity: "error", range: null,
            details: { kind: "strategy_program", error_type: "SyntaxError", line: 1 } }],
        } : { valid: true, issues: [] } });
      }
      if (path === "/api/research-runs") {
        submissions.push(route.request().postDataJSON());
        return route.fulfill({ status: 202, json: { id: "run_direct" } });
      }
      return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    });
    const mount = async () => {
      await page.goto("https://exposure.test/");
      await page.addStyleTag({ content: styles });
      await page.addScriptTag({ content: script });
    };
    await mount();
    await page.getByLabel("Strategy mode", { exact: true }).selectOption("direct");
    await expect(page.getByLabel("Python source", { exact: true })).toContainText("def decide");
    await expect(page.getByLabel("Alpha formula", { exact: true })).toHaveCount(0);
    await expect(page.getByLabel("Holdings count", { exact: true })).toHaveCount(0);
    await page.getByLabel("Parameters (JSON)", { exact: true }).fill("{");
    await page.getByRole("button", { name: "Run backtest", exact: true }).click();
    await expect(page.getByRole("alert")).toContainText("JSON");
    await expect(page.getByLabel("Parameters (JSON)", { exact: true })).toBeFocused();
    await page.getByLabel("Python source", { exact: true }).focus();
    await expect(page.locator("#python-parameters-error")).toContainText("JSON");
    expect(submissions).toHaveLength(0);
    await mount();
    await expect(page.getByLabel("Parameters (JSON)", { exact: true })).toHaveValue("{");
    await page.getByLabel("Parameters (JSON)", { exact: true }).fill('{"improvement": 0.03}');
    await page.getByLabel("Python source", { exact: true }).fill("def decide(:");
    await page.getByRole("button", { name: "Check configuration" }).click();
    await expect(page.getByLabel("Configuration issues")).toContainText("line 1");
    await expect(page.locator("#python-source-error")).toContainText("line 1");
    const source = "def decide(context, state, parameters):\n    return {'output': None, 'state': state}\n";
    await page.getByLabel("Python source", { exact: true }).fill(source);
    await expect(page.getByLabel("Configuration issues")).not.toBeVisible();
    await page.getByRole("button", { name: "Check configuration" }).click();
    await expect(page.getByText("Configuration is valid.", { exact: false })).toBeVisible();
    expect(checks[1]).toMatchObject({ strategy_mode: "direct", program: {
      source, parameters: { improvement: 0.03 },
      data_requirements: { field_ids: ["price.close.adjusted"], history_sessions: 6 },
    } });
    expect(checks[1]).not.toHaveProperty("formula");
    expect(checks[1]).not.toHaveProperty("holdings_count");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: `../../.local/browser-tests/direct-python-${width}.png`, fullPage: true });
    await page.getByRole("button", { name: "Run backtest", exact: true }).click();
    await expect.poll(() => submissions.length).toBe(1);
    expect(submissions[0]).toMatchObject(checks[1]);
    expect(submissions[0]).not.toHaveProperty("exposure_expression");
  });
}

test("switching back to built-in Framework retains the inactive Python draft", async ({ page }) => {
  await page.route("https://exposure.test/**", route => route.fulfill({
    contentType: "text/html", body: '<div id="root"></div>',
  }));
  await page.goto("https://exposure.test/");
  await page.addStyleTag({ content: styles });
  await page.addScriptTag({ content: script });
  const mode = page.getByLabel("Strategy mode", { exact: true });
  await mode.selectOption("direct");
  await page.getByLabel("Python source", { exact: true }).fill("private draft");
  await mode.selectOption("framework");
  await expect(page.getByLabel("Python source", { exact: true })).toHaveCount(0);
  await expect(page.getByLabel("Alpha formula", { exact: true })).toBeVisible();
  await mode.selectOption("direct");
  await expect(page.getByLabel("Python source", { exact: true })).toHaveValue("private draft");
  await expect(page.getByLabel("Parameters (JSON)", { exact: true })).toHaveValue('{"improvement": 0.02}');
  await expect(page.getByLabel("Declared fields", { exact: true })).toHaveValue("price.close.adjusted");
});
test.beforeAll(async () => {
  const result = await build({
    configFile: false, logLevel: "silent", esbuild: { jsx: "automatic" },
    define: { "process.env.NODE_ENV": JSON.stringify("production") },
    build: { write: false, minify: false, lib: {
      entry: fileURLToPath(new URL("./fixtures/selection-exposure.tsx", import.meta.url)),
      formats: ["iife"], name: "SelectionExposureFixture",
    } },
  });
  if ("on" in result) throw new Error("Expected one-off build");
  const chunk = (Array.isArray(result) ? result : [result]).flatMap(bundle => bundle.output)
    .find(output => output.type === "chunk" && output.isEntry);
  if (chunk?.type !== "chunk") throw new Error("Missing component bundle");
  script = chunk.code;
});

for (const weighting of ["rank_weight", "inverse_volatility"] as const) {
test(`Exposure, ${weighting}, retained draft and submission share one source`, async ({ page }) => {
  const diagnostics: Record<string, unknown>[] = [];
  const submissions: Record<string, unknown>[] = [];
  const localContexts: string[] = [];
  await page.route("https://exposure.test/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/alpha/diagnostics") {
      localContexts.push(route.request().postDataJSON().context);
      return route.fulfill({ json: { valid: true, diagnostics: [] } });
    }
    if (path === "/api/research/diagnostics") {
      diagnostics.push(route.request().postDataJSON());
      return route.fulfill({ json: { valid: true, issues: [] } });
    }
    if (path === "/api/research-runs") {
      submissions.push(route.request().postDataJSON());
      return route.fulfill({ json: { id: "run_exposure" }, status: 202 });
    }
    return route.fulfill({ contentType: "text/html", body: `${fontStylesheet}<div id="root"></div>` });
  });
  const mount = async () => {
    await serveBrandAssets(page);
    await page.goto("https://exposure.test/");
    await page.addStyleTag({ content: styles });
    await page.addScriptTag({ content: script });
    await page.evaluate(() => document.fonts.ready);
  };
  await mount();
  await expect(page.getByText(/Framework · Decision modules\. Decide/)).toBeVisible();
  await page.getByRole("button", { name: "Run settings", exact: true }).click();
  await expect(page.getByLabel("Portfolio weighting", { exact: false })).toHaveValue("equal_weight");
  await page.getByLabel("Portfolio weighting", { exact: false }).selectOption(weighting);
  if (weighting === "inverse_volatility") {
    await expect(page.getByLabel("Volatility window", { exact: false })).toHaveValue("20");
    await page.getByLabel("Volatility window", { exact: false }).fill("10");
  }
  await expect(page.getByLabel("Exposure expression", { exact: true })).toHaveText("1");
  await expect(page.getByRole("radio", { name: "Fixed percentage", exact: true })).toHaveCount(0);
  await page.getByLabel("Exposure expression", { exact: true }).fill("0.7");
  await expect(page.getByLabel("Exposure expression", { exact: true })).toHaveText("0.7");
  await mount();
  await page.getByRole("button", { name: "Run settings", exact: true }).click();
  await expect(page.getByLabel("Portfolio weighting", { exact: false })).toHaveValue(weighting);
  if (weighting === "inverse_volatility") {
    await expect(page.getByLabel("Volatility window", { exact: false })).toHaveValue("10");
  }
  await expect(page.getByLabel("Exposure expression", { exact: true })).toHaveText("0.7");
  await page.getByLabel("Exposure expression", { exact: true }).fill("7 / 10");
  await expect(page.getByLabel("Fixed exposure (%)", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Run settings", exact: true }).click();
  await page.getByRole("button", { name: "Check configuration" }).click();
  await expect(page.getByText("Configuration is valid.", { exact: false })).toBeVisible();
  expect(diagnostics).toHaveLength(1);
  expect(diagnostics[0]).toMatchObject({ exposure_expression: "7 / 10", weighting, volatility_window: weighting === "inverse_volatility" ? 10 : 20, selection_every_sessions: 5, initial_cash_cny: "100000" });
  expect(diagnostics[0]).not.toHaveProperty("request_id");
  expect(submissions).toHaveLength(0);
  await page.getByRole("button", { name: "Run settings", exact: true }).click();
  await page.getByLabel("Exposure expression", { exact: true }).fill("0");
  await expect(page.getByText("Configuration is valid.", { exact: false })).not.toBeVisible();
  await expect(page.getByLabel("Exposure expression", { exact: true })).toHaveText("0");
  await expect.poll(() => localContexts.includes("exposure")).toBe(true);
  await page.screenshot({ path: `../../.local/browser-tests/selection-${weighting}.png`, fullPage: true });
  await page.getByRole("button", { name: "Run settings", exact: true }).click();
  await page.getByRole("button", { name: "Run backtest", exact: true }).click();
  await expect.poll(() => submissions.length).toBe(1);
  expect(submissions[0]).toMatchObject({ exposure_expression: "0", weighting, volatility_window: weighting === "inverse_volatility" ? 10 : 20, selection_every_sessions: 5, initial_cash_cny: "100000" });
  expect(submissions[0]).toHaveProperty("request_id");
  expect(submissions[0]).not.toHaveProperty("rebalance_every_sessions");
});

}

test("configuration checks show rejection and recover from an unavailable service", async ({ page }) => {
  let checks = 0;
  await page.route("https://exposure.test/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/alpha/diagnostics") return route.fulfill({ json: { valid: true, diagnostics: [] } });
    if (path === "/api/research/diagnostics") {
      checks++;
      if (checks === 1) return route.fulfill({ json: {
        valid: false, issues: [{ code: "EXPOSURE_OUT_OF_RANGE", field: "exposure_expression",
          message: "Exposure must be between zero and one.", severity: "error", range: null, details: { kind: "literal", expected: [0, 1], actual: "outside_finite_range" } }],
      } });
      if (checks === 2) return route.fulfill({ status: 503, body: "Unavailable" });
      return route.fulfill({ json: { valid: true, issues: [] } });
    }
    return route.fulfill({ contentType: "text/html", body: `${fontStylesheet}<div id="root"></div>` });
  });
  await serveBrandAssets(page);
    await page.goto("https://exposure.test/");
  await page.addStyleTag({ content: styles });
  await page.addScriptTag({ content: script });
    await page.evaluate(() => document.fonts.ready);
  await page.getByRole("button", { name: "Run settings", exact: true }).click();
  await page.getByLabel("Exposure expression", { exact: true }).fill("1 + 0.1");
  await page.getByRole("button", { name: "Run settings", exact: true }).click();
  const check = page.getByRole("button", { name: "Check configuration" });
  await check.click();
  await expect(page.getByLabel("Configuration issues")).toContainText("Position sizing formula");
  await page.getByRole("button", { name: "Run settings", exact: true }).click();
  await page.getByLabel("Exposure expression", { exact: true }).fill("0.3");
  await page.getByRole("button", { name: "Run settings", exact: true }).click();
  await expect(page.getByLabel("Configuration issues")).not.toBeVisible();
  await check.click();
  await expect(page.getByText("Configuration check is unavailable. Try again.")).toBeVisible();
  await expect(check).toBeEnabled();
  await check.click();
  await expect(page.getByText("Configuration is valid.", { exact: false })).toBeVisible();
  expect(checks).toBe(3);
});


test("Exposure completion excludes stock scope and keeps daily expression in the draft", async ({ page }) => {
  await page.route("https://exposure.test/**", route => {
    if (new URL(route.request().url()).pathname === "/api/alpha/diagnostics") {
      return route.fulfill({ json: { valid: true, diagnostics: [] } });
    }
    return route.fulfill({ contentType: "text/html", body: `${fontStylesheet}<div id="root"></div>` });
  });
  const mount = async () => {
    await serveBrandAssets(page);
    await page.goto("https://exposure.test/");
    await page.addStyleTag({ content: styles });
    await page.addScriptTag({ content: script });
    await page.evaluate(() => document.fonts.ready);
  };
  await mount();
  await page.getByRole("button", { name: "Run settings", exact: true }).click();
  const editor = page.getByLabel("Exposure expression", { exact: true });
  await editor.fill("");
  await editor.press("Control+Space");
  await expect(page.getByRole("listbox", { name: "Completions" }).getByRole("option").filter({ hasText: "universe_return" })).toBeVisible();
  await expect(page.getByRole("listbox", { name: "Completions" }).getByRole("option").filter({ hasText: "rank" })).toHaveCount(0);
  await expect(page.getByRole("listbox", { name: "Completions" }).getByRole("option").filter({ hasText: "close" })).toHaveCount(0);
  await editor.press("Escape");
  const expression = "if_else(universe_return() > 0, 1, 0.3)";
  await editor.fill(expression);
  await expect(page.getByLabel("Fixed exposure (%)", { exact: true })).toHaveCount(0);
  await mount();
  await page.getByRole("button", { name: "Run settings", exact: true }).click();
  await expect(page.getByLabel("Exposure expression", { exact: true })).toHaveText(expression);
  await page.getByRole("button", { name: "Run settings", exact: true }).click();
  const signal = page.getByLabel("Alpha formula", { exact: true });
  await signal.fill("");
  await signal.press("Control+Space");
  await expect(page.getByRole("listbox", { name: "Completions" }).getByRole("option").filter({ hasText: "rank" })).toBeVisible();
  await expect(page.getByRole("listbox", { name: "Completions" }).getByRole("option").filter({ hasText: "close" })).toBeVisible();
});

for (const weighting of ["equal_weight", "rank_weight"] as const) {
  test(`Leaving invalid inverse window for ${weighting} keeps a runnable form`, async ({ page }) => {
    const submissions: Record<string, unknown>[] = [];
    await page.route("https://exposure.test/**", async route => {
      const path = new URL(route.request().url()).pathname;
      if (path === "/api/alpha/diagnostics") return route.fulfill({ json: { valid: true, diagnostics: [] } });
      if (path === "/api/research-runs") {
        submissions.push(route.request().postDataJSON());
        return route.fulfill({ json: { id: "run_window" }, status: 202 });
      }
      return route.fulfill({ contentType: "text/html", body: `${fontStylesheet}<div id="root"></div>` });
    });
    await serveBrandAssets(page);
    await page.goto("https://exposure.test/");
    await page.addStyleTag({ content: styles });
    await page.addScriptTag({ content: script });
    await page.evaluate(() => document.fonts.ready);
    await page.getByRole("button", { name: "Run settings", exact: true }).click();
    const selector = page.getByLabel("Portfolio weighting", { exact: false });
    await selector.selectOption("inverse_volatility");
    await page.getByLabel("Volatility window", { exact: false }).fill("253");
    await page.getByRole("button", { name: "Run backtest", exact: true }).click();
    await expect(page.getByRole("alert")).toContainText("Volatility window");
    await selector.selectOption(weighting);
    await expect(page.getByLabel("Volatility window", { exact: false })).not.toBeVisible();
    await expect(page.getByRole("button", { name: "Check configuration" })).toBeEnabled();
    await page.getByRole("button", { name: "Run settings", exact: true }).click();
  await page.getByRole("button", { name: "Run backtest", exact: true }).click();
    await expect.poll(() => submissions.length).toBe(1);
    expect(submissions[0]).toMatchObject({ weighting, volatility_window: 20 });
  });
}

for (const width of [1280, 390, 320]) {
  test(`Research workbench keeps settings compact and keyboard accessible at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 964 });
    await page.route("https://exposure.test/**", route => {
      if (new URL(route.request().url()).pathname === "/api/alpha/diagnostics") {
        return route.fulfill({ json: { valid: true, diagnostics: [] } });
      }
      return route.fulfill({ contentType: "text/html", body: `${fontStylesheet}<div id="root"></div>` });
    });
    await serveBrandAssets(page);
    await page.goto("https://exposure.test/");
    await page.addStyleTag({ content: styles });
    await page.addScriptTag({ content: script });
    await page.evaluate(() => document.fonts.ready);
    const dialog = page.getByRole("region", { name: "Run settings", exact: true });
    const trigger = page.getByRole("button", { name: "Run settings", exact: true });
    await expect(dialog).not.toBeVisible();
    await expect(page.getByRole("button", { name: "Run backtest" })).toBeInViewport();
    const notes = page.getByLabel("Notes", { exact: true });
    await expect(notes).not.toBeVisible();
    const notesDisclosure = page.locator("summary").filter({ hasText: /^Notes$/ });
    await notesDisclosure.focus();
    await notesDisclosure.press("Enter");
    await expect(notes).toBeVisible();
    await trigger.click();
    await expect(dialog).toBeVisible();
    await expect(page.getByRole("tooltip")).toHaveCount(0);
    const help = page.getByRole("button", { name: "Cash requirements" });
    await help.hover();
    await expect(page.getByRole("tooltip")).toContainText("two decimal places");
    await help.focus();
    await help.press("Escape");
    await expect(page.getByRole("tooltip")).toHaveCount(0);
    await page.getByLabel("Initial cash (CNY)", { exact: true }).focus();
    await help.click();
    await expect(page.getByRole("tooltip")).toBeVisible();

    await page.getByLabel("Initial cash (CNY)", { exact: true }).focus();
    await page.setViewportSize({ width, height: 500 });
    for (const name of ["Weighting help", "Exposure formula help"]) {
      const exampleHelp = page.getByRole("button", { name, exact: true });
      await exampleHelp.evaluate((element) => element.scrollIntoView({ block: "center" }));
      await exampleHelp.click();
      const tooltip = page.getByRole("tooltip");
      await expect(tooltip).toContainText("50,000 CNY");
      const bounds = await tooltip.boundingBox();
      expect(bounds).not.toBeNull();
      expect(bounds!.y).toBeGreaterThanOrEqual(0);
      expect(bounds!.y + bounds!.height).toBeLessThanOrEqual(500);
      expect(bounds!.x).toBeGreaterThanOrEqual(0);
      expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(width);
      await exampleHelp.press("Escape");
      await expect(tooltip).toHaveCount(0);
    }
    await page.setViewportSize({ width, height: 964 });

    await page.getByLabel("Initial cash (CNY)", { exact: false }).fill("250000");
    await trigger.click();
    await expect(dialog).not.toBeVisible();
    await expect(trigger).toBeFocused();
    await trigger.click();
    await expect(page.getByLabel("Initial cash (CNY)", { exact: false })).toHaveValue("250000");
    await expect(trigger).toHaveAttribute("aria-expanded", "true");
    await expect(page.getByRole("textbox", { name: "Alpha formula", exact: true })).toBeVisible();
    await trigger.click();
    await page.getByRole("radio", { name: "Factor Evaluation" }).check();
    await expect(page.getByRole("button", { name: "Run evaluation" })).toBeVisible();
    await trigger.click();
    await expect(page.getByLabel("Portfolio weighting", { exact: false })).not.toBeVisible();
    await page.getByRole("button", { name: "Run settings", exact: true }).click();
    await page.getByLabel("Notes", { exact: true }).fill("Compare the signal across market regimes.");
    const browse = page.getByRole("button", { name: "Browse fields", exact: true });
    await browse.click();
    const fields = page.getByRole("complementary", { name: "Field browser" });
    await expect(fields).toBeVisible();
    await expect(fields.getByRole("searchbox", { name: "Search fields" })).toBeFocused();
    await fields.getByRole("searchbox").fill("close");
    await expect(fields.getByRole("button", { name: "Adjusted close" })).toBeVisible();
    await expect(fields.locator("#data-field-detail")).toContainText("causal cumulative-adjusted close");
    await fields.getByRole("searchbox").fill("not_a_field");
    await expect(fields.getByText("No fields match these filters.")).toBeVisible();
    await fields.getByRole("button", { name: "Clear search" }).click();
    await fields.getByRole("searchbox").press("Escape");
    await expect(fields).not.toBeVisible();
    await expect(browse).toBeFocused();
    await expect(page.getByRole("textbox", { name: "Alpha formula", exact: true })).toHaveText("close");
    await browse.click();
    await page.getByRole("button", { name: "Close field browser" }).click();
    await expect(fields).not.toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: `../../.local/browser-tests/research-workbench-${width}.png`, fullPage: true });
    await page.getByRole("button", { name: "简体中文", exact: true }).click();
    await page.evaluate(() => document.fonts.ready);
    await expect(page.getByRole("textbox", { name: "Alpha 公式", exact: true })).toHaveText("close");
    await expect(page.getByLabel("备注", { exact: true })).toHaveValue("Compare the signal across market regimes.");
    await expect(page.getByRole("button", { name: "运行评估", exact: true })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: test.info().outputPath(`research-zh-${width}.png`), fullPage: true });
  });
}

test("switching during configuration validation preserves inputs and translates the eventual failure", async ({ page }) => {
  let finish!: () => void;
  const pending = new Promise<void>((resolve) => { finish = resolve; });
  const requests: unknown[] = [];
  await page.route("https://exposure.test/**", async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/alpha/diagnostics") return route.fulfill({ json: { valid: true, diagnostics: [] } });
    if (path === "/api/research/diagnostics") {
      requests.push(route.request().postDataJSON());
      await pending;
      return route.fulfill({ json: { valid: false, issues: [{
        code: "WINDOW_OUT_OF_RANGE", field: "formula", message: "Window must be between 1 and 252",
        severity: "error", details: { kind: "window", expected: [1, 252], actual: "253" },
        range: { start: { offset: 15, line: 1, column: 16 }, end: { offset: 18, line: 1, column: 19 } },
      }] } });
    }
    return route.fulfill({ contentType: "text/html", body: `${fontStylesheet}<div id="root"></div>` });
  });
  await serveBrandAssets(page);
  await page.goto("https://exposure.test/");
  await page.addStyleTag({ content: styles });
  await page.addScriptTag({ content: script });
  await page.getByLabel("Alpha formula", { exact: true }).fill("ts_mean(close, 253)");
  await page.getByRole("button", { name: "Run settings", exact: true }).click();
  const cash = page.locator("#initial-cash");
  await cash.fill("250000");
  await page.getByRole("button", { name: "Check configuration" }).click();
  await expect(page.getByText("Checking configuration…", { exact: true })).toBeVisible();
  await cash.focus();
  await page.getByRole("button", { name: "简体中文", exact: true }).dispatchEvent("click");
  await expect(page.getByText("正在检查配置…", { exact: true })).toBeVisible();
  await expect(cash).toBeFocused();
  await expect(page.getByRole("region", { name: "运行设置", exact: true })).toBeVisible();
  await expect(page.getByLabel("初始资金（CNY）", { exact: true })).toHaveValue("250000");
  finish();
  await expect(page.getByLabel("配置问题")).toContainText("窗口必须在 1 到 252 之间，实际为 253。");
  await page.getByRole("button", { name: "English", exact: true }).click();
  await expect(page.getByLabel("Configuration issues")).toContainText("Window must be between 1 and 252; received 253.");
  await expect(page.getByLabel("Alpha formula", { exact: true })).toHaveText("ts_mean(close, 253)");
  expect(requests).toHaveLength(1);
  expect(requests[0]).toMatchObject({ formula: "ts_mean(close, 253)", initial_cash_cny: "250000" });
  expect(requests[0]).not.toHaveProperty("locale");
});

for (const width of [1280, 390, 320]) {
  test(`Missing required settings are reachable from Run at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 964 });
    let submissions = 0;
    await page.route("https://exposure.test/**", route => {
      const path = new URL(route.request().url()).pathname;
      if (path === "/api/alpha/diagnostics") return route.fulfill({ json: { valid: true, diagnostics: [] } });
      if (path === "/api/research-runs") { submissions++; return route.fulfill({ status: 202, json: { id: "run_valid" } }); }
      return route.fulfill({ contentType: "text/html", body: `${fontStylesheet}<div id="root"></div>` });
    });
    await serveBrandAssets(page);
    await page.goto("https://exposure.test/");
    await page.addStyleTag({ content: styles });
    await page.addScriptTag({ content: script });
    await page.evaluate(() => document.fonts.ready);
    await expect(page.getByLabel("Holdings count", { exact: true })).toBeVisible();
    await expect(page.getByLabel("Selection interval (trading days)", { exact: true })).toHaveValue("5");
    await page.getByRole("button", { name: "Run settings", exact: true }).click();
    await page.getByLabel("Initial cash (CNY)", { exact: true }).fill("");
    await page.getByRole("button", { name: "Run settings", exact: true }).click();
    await page.getByRole("button", { name: "Run backtest", exact: true }).click();
    await expect(page.getByRole("alert")).toContainText("Initial cash");
    await expect(page.getByLabel("Initial cash (CNY)", { exact: true })).toBeFocused();
    expect(submissions).toBe(0);
    await page.getByLabel("Initial cash (CNY)", { exact: true }).fill("100000");
    await page.getByLabel("Exposure expression", { exact: true }).fill("1.1");
    await page.getByRole("button", { name: "Run backtest", exact: true }).click();
    await expect(page.getByRole("alert")).toContainText("between 0 and 1");
    await expect(page.getByLabel("Exposure expression", { exact: true })).toBeFocused();
    expect(submissions).toBe(0);
    const expression = "if_else(universe_return() > 0, 1, 0.3)";
    await page.getByLabel("Exposure expression", { exact: true }).fill(expression);
    await page.getByRole("button", { name: "Run settings", exact: true }).click();
    await page.getByLabel("Alpha formula", { exact: true }).fill("");
    await page.getByRole("button", { name: "Run backtest", exact: true }).click();
    await expect(page.getByLabel("Alpha formula", { exact: true })).toBeFocused();
    expect(submissions).toBe(0);
    await page.getByLabel("Alpha formula", { exact: true }).fill("close");
    await page.getByRole("button", { name: "Run backtest", exact: true }).click();
    await expect.poll(() => submissions).toBe(1);
  });
}

for (const width of [1280, 390]) {
  test(`built-in stop loss validates, persists and submits at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 964 });
    const submissions: Record<string, unknown>[] = [];
    await page.route("https://exposure.test/**", route => {
      const path = new URL(route.request().url()).pathname;
      if (path === "/api/alpha/diagnostics") return route.fulfill({ json: { valid: true, diagnostics: [] } });
      if (path === "/api/research-runs") {
        submissions.push(route.request().postDataJSON());
        return route.fulfill({ status: 202, json: { id: "run_stop_loss" } });
      }
      return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    });
    const mount = async () => {
      await page.goto("https://exposure.test/");
      await page.addStyleTag({ content: styles });
      await page.addScriptTag({ content: script });
    };
    await mount();
    await page.locator(".research-risk-options > summary").click();
    const threshold = page.getByLabel("Stop loss (%)", { exact: true });
    await expect(threshold).toHaveValue("");
    await expect(page.locator("#stop-loss-help")).toContainText("next Open");
    await threshold.fill("100");
    await page.locator(".research-risk-options > summary").click();
    await expect(threshold).not.toBeVisible();
    await page.getByRole("button", { name: "Run backtest", exact: true }).click();
    await expect(threshold).toBeFocused();
    await expect(threshold).toHaveAttribute("aria-invalid", "true");
    expect(submissions).toHaveLength(0);
    await threshold.fill("10");
    await mount();
    await page.locator(".research-risk-options > summary").click();
    await expect(threshold).toHaveValue("10");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: `../../.local/browser-tests/stop-loss-${width}.png`, fullPage: true });
    await page.getByRole("button", { name: "Run backtest", exact: true }).click();
    await expect.poll(() => submissions.length).toBe(1);
    expect(submissions[0]).toMatchObject({ modules: { risk_management: {
      kind: "builtin_risk/v1", stop_loss_threshold: 0.1,
    } } });
  });
}

for (const width of [1280, 390]) {
  test(`portfolio drawdown requires complete policy and persists at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 964 });
    const submissions: Record<string, unknown>[] = [];
    await page.route("https://exposure.test/**", route => {
      const path = new URL(route.request().url()).pathname;
      if (path === "/api/alpha/diagnostics") return route.fulfill({ json: { valid: true, diagnostics: [] } });
      if (path === "/api/research-runs") {
        submissions.push(route.request().postDataJSON());
        return route.fulfill({ status: 202, json: { id: "run_drawdown" } });
      }
      return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    });
    const mount = async () => {
      await page.goto("https://exposure.test/");
      await page.addStyleTag({ content: styles });
      await page.addScriptTag({ content: script });
    };
    await mount();
    await page.locator(".research-risk-options > summary").click();
    const threshold = page.getByLabel("Drawdown threshold (%)", { exact: true });
    const cap = page.getByLabel("Maximum stock exposure (%)", { exact: true });
    const cooldown = page.getByLabel("Cooldown (trading sessions)", { exact: true });
    for (const input of [threshold, cap, cooldown]) await expect(input).toHaveValue("");
    await threshold.fill("10");
    await page.locator(".research-risk-options > summary").click();
    await page.getByRole("button", { name: "Run backtest", exact: true }).click();
    await expect(cap).toBeFocused();
    await expect(cap).toHaveAttribute("aria-invalid", "true");
    expect(submissions).toHaveLength(0);
    await cap.fill("30");
    await cooldown.fill("2");
    await mount();
    await page.locator(".research-risk-options > summary").click();
    await expect(threshold).toHaveValue("10");
    await expect(cap).toHaveValue("30");
    await expect(cooldown).toHaveValue("2");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: `../../.local/browser-tests/drawdown-${width}.png`, fullPage: true });
    await page.getByRole("button", { name: "Run backtest", exact: true }).click();
    await expect.poll(() => submissions.length).toBe(1);
    expect(submissions[0]).toMatchObject({ modules: { risk_management: {
      kind: "builtin_risk/v1", portfolio_drawdown: {
        drawdown_threshold: 0.1, maximum_stock_exposure: 0.3, cooldown_sessions: 2,
      },
    } } });
  });
}


test("folder popup dismisses with Escape and outside click", async ({ page }) => {
  await page.route("https://exposure.test/**", route => new URL(route.request().url()).pathname === "/api/alpha/diagnostics"
    ? route.fulfill({ json: { valid: true, diagnostics: [] } })
    : route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' }));
  await page.goto("https://exposure.test/");
  await page.addStyleTag({ content: styles });
  await page.addScriptTag({ content: script });
  const trigger = page.locator(".research-folder-navigation").getByText("Default folder", { exact: true }).first();
  await trigger.click();
  await expect(page.getByLabel("New Folder", { exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByLabel("New Folder", { exact: true })).not.toBeVisible();
  await trigger.click();
  await expect(page.getByLabel("New Folder", { exact: true })).toBeVisible();
  await page.getByLabel("Research name", { exact: true }).click();
  await expect(page.getByLabel("New Folder", { exact: true })).not.toBeVisible();
});


test("Python field browser copies the canonical declaration ID", async ({ page, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await page.route("https://exposure.test/**", route => new URL(route.request().url()).pathname === "/api/alpha/diagnostics"
    ? route.fulfill({ json: { valid: true, diagnostics: [] } })
    : route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' }));
  await page.goto("https://exposure.test/");
  await page.addStyleTag({ content: styles });
  await page.addScriptTag({ content: script });
  await page.getByLabel("Strategy mode", { exact: true }).selectOption("direct");
  await page.getByRole("button", { name: "Browse fields" }).click();
  await page.getByRole("button", { name: "Copy Python field ID" }).click();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe("price.close.adjusted");
  await page.keyboard.press("Escape");
  await page.getByLabel("Declared fields", { exact: true }).fill(await page.evaluate(() => navigator.clipboard.readText()));
  await expect(page.getByLabel("Declared fields", { exact: true })).toHaveValue("price.close.adjusted");
});


test("new research confirmation cancels without losing the saved draft", async ({ page }) => {
  await page.route("https://exposure.test/**", route => new URL(route.request().url()).pathname === "/api/alpha/diagnostics"
    ? route.fulfill({ json: { valid: true, diagnostics: [] } })
    : route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' }));
  const mount = async () => {
    await page.goto("https://exposure.test/");
    await page.addStyleTag({ content: styles });
    await page.addScriptTag({ content: script });
  };
  await mount();
  await page.getByLabel("Research name", { exact: true }).fill("Keep this draft");
  await page.getByRole("button", { name: "New research", exact: true }).click();
  const dialog = page.getByRole("alertdialog");
  await expect(dialog).toBeVisible();
  await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.getByLabel("Research name", { exact: true })).toHaveValue("Keep this draft");
  await mount();
  await expect(page.getByLabel("Research name", { exact: true })).toHaveValue("Keep this draft");
  await page.getByRole("button", { name: "New research", exact: true }).click();
  await page.keyboard.press("Escape");
  await expect(dialog).not.toBeVisible();
  await expect(page.getByRole("button", { name: "New research", exact: true })).toBeFocused();
  await page.getByRole("button", { name: "New research", exact: true }).click();
  await dialog.getByRole("button", { name: "New research", exact: true }).click();
  await expect(page.getByLabel("Research name", { exact: true })).toHaveValue("");
  await mount();
  await expect(page.getByLabel("Research name", { exact: true })).toHaveValue("");
});
