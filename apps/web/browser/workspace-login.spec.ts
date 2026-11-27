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

test("首页认证入口共用邮箱界面，验证成功直接进入工作区", async ({ page }, info) => {
  await page.setViewportSize({ width: 1200, height: 760 });
  await page.route(url => url.pathname === "/auth/email/send", async route => {
    expect(route.request().postDataJSON()).toEqual({ email: "researcher@example.com" });
    await route.fulfill({ status: 202 });
  });
  await page.route(url => url.pathname === "/auth/email/verify", async route => {
    const { email, code } = route.request().postDataJSON();
    expect(email).toBe("researcher@example.com");
    if (code === "123456") await route.fulfill({ json: { returnPath: "/workspace" } });
    else await route.fulfill({ status: 401 });
  });
  await page.route(url => url.pathname === "/workspace", route =>
    route.fulfill({ contentType: "text/html", body: "<h1>Research workspace</h1>" }));

  await page.goto("/?lang=zh");
  const header = page.getByRole("banner");
  await expect(header.getByRole("link", { name: "登录", exact: true })).toHaveAttribute("href", "/auth/login?lang=zh");
  await header.getByRole("link", { name: "开始使用", exact: true }).click();
  const welcome = page.getByRole("heading", { name: "欢迎使用", exact: true });
  await expect(welcome).toHaveCSS("color", "rgb(32, 33, 36)");
  await expect(welcome).toHaveCSS("font-size", "20px");
  const google = page.getByRole("link", { name: "使用 Google 继续", exact: true });
  await expect(google).toHaveAttribute("href", "/auth/google?lang=zh");
  await expect(google).toHaveCSS("width", "338px");
  await expect(google).toHaveCSS("height", "44px");
  await expect(page.getByRole("link", { name: "服务条款", exact: true })).toHaveAttribute("href", "/terms?lang=zh");
  await expect(page.getByRole("link", { name: "隐私政策", exact: true })).toHaveAttribute("href", "/privacy?lang=zh");
  await page.screenshot({ path: info.outputPath("auth-welcome-zh.png") });
  await page.getByRole("textbox", { name: "邮箱地址", exact: true }).fill("researcher@example.com");
  await page.getByRole("button", { name: "使用邮箱继续", exact: true }).click();
  await expect(page.getByRole("heading", { name: "输入验证码", exact: true })).toHaveCSS("color", "rgb(32, 33, 36)");
  await expect(page.getByText("researcher@example.com", { exact: true })).toBeVisible();
  const slots = page.locator("[data-slot=input-otp-slot]");
  await expect(slots).toHaveCount(6);
  await expect(slots.first()).toHaveCSS("width", "48px");
  await expect(slots.first()).toBeFocused();
  const submit = page.getByRole("button", { name: "验证并继续", exact: true });
  await expect(submit).toBeDisabled();
  await expect(submit).toHaveCSS("background-color", "rgb(230, 230, 228)");
  await page.screenshot({ path: info.outputPath("auth-code-zh.png") });

  await page.keyboard.type("654321");
  await submit.click();
  await expect(page.getByRole("alert")).toHaveText("验证码错误或已过期。");
  await slots.first().focus();
  await page.keyboard.type("123456");
  await submit.click();
  await expect(page).toHaveURL("https://workbench.fixture/workspace");
  await expect(page.getByRole("heading", { name: "Research workspace" })).toBeVisible();
});
