import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, expect, test } from "vitest";
import { i18n } from "../i18n";
import { CloseRiskFacts } from "./CloseRiskFacts";

beforeEach(async () => { await i18n.changeLanguage("zh-CN"); });
afterEach(async () => { await i18n.changeLanguage("en"); });

test("shows authoritative Close facts separately from Open performance", () => {
  const markup = renderToStaticMarkup(<CloseRiskFacts session="2026-08-05" nav="9994.91234567890123456789" positions={[{
    instrument_id: "equity:600001.SH", execution_shares: 1000, adjusted_units: "500",
    remaining_acquisition_cost_cny: "100051e-1", holding_age: 2,
    holding_cycle_started_session: "2026-08-04", last_close_adjusted_price: "18.123456",
  }]} />);
  for (const text of ["收盘风险净值", "9,994.91", "开盘后净值", "10,005.10", "18.1235", "1,000", "2026-08-04", "持有时长（交易日）"]) {
    expect(markup).toContain(text);
  }
  expect(markup).toContain('aria-label="收盘持仓"');
  expect(markup).toContain('title="9994.91234567890123456789"');
  expect(markup).toContain('title="10005.1"');
  expect(markup).toContain('title="18.123456"');
});
