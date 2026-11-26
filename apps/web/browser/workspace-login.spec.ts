import { expect, test } from "./workbench-fixture";

test("登录过期后仍可回到同一份追踪报告", async ({ page }) => {
  await page.route("**/api/workspace/account", route => route.fulfill({ status: 401 }));
  await page.goto("/daily-tracks?track=T1&report=R2");
  const login = page.getByRole("link", { name: /sign in|log in|登录/i });
  const href = await login.getAttribute("href");
  const next = new URL(href!, page.url());
  expect(next.pathname).toBe("/auth/login");
  expect(Object.fromEntries(next.searchParams)).toEqual({ page: "daily-tracks", track: "T1", report: "R2" });
});
