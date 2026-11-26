import { serveBrandAssets } from "./brand-assets";
import { expect, test } from "@playwright/test";
import { buildModuleProductFixture } from "./build-product-fixture";
import type { ChatLink } from "../src/research/console-navigation";
import type { History } from "../src/research/useConversation";

let files: Awaited<ReturnType<typeof buildModuleProductFixture>>;
const origin = "https://console.fixture";
const chatPath = "/api/workspace/projects/standalone/conversations/c1";
test.use({ viewport: { width: 1440, height: 900 }, colorScheme: "dark" });
test.beforeAll(async () => {
  test.setTimeout(120_000);
  files = await buildModuleProductFixture(new URL("../src/main.tsx", import.meta.url));
});

test.beforeEach(async ({ page }) => {
  let chats: ChatLink[] = [{ id: "c1", project: "standalone", title: "动量研究", status: "running", updated_at: Date.UTC(2026, 10, 25) }];
  const history: History = { id: "c1", last_entry: 1, messages: [{ id: 1, kind: "user", text: "解释动量" }],
    before: null, running: true, partial: "**研究中**", activities: [], queued: [], awaiting_completion: false, failure: null, can_continue: false };
  await page.routeWebSocket("**/conversations/*/live", () => {});
  await page.route(origin + "/**", async route => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (path === "/api/workspace/account") return route.fulfill({ json: { researcher_id: "r1", email: "r@example.test", name: "研究员", plan: "free" } });
    if (path === "/api/workspace/projects") return route.fulfill({ json: { items: [] } });
    if (path === "/api/workspace/conversations") return route.fulfill({ json: { items: chats } });
    if (path === chatPath && req.method() === "DELETE") {
      chats = [];
      return route.fulfill({ json: { deleted: true } });
    }
    if (path === chatPath + "/read") return route.fulfill({ json: { read: true } });
    if (path === chatPath) return route.fulfill({ json: history });
    if (path.endsWith("/conversations/pending")) return route.fulfill({ json: { ...history, id: "pending",
      running: false, partial: "", messages: [], queued: [{ id: 2, kind: "user", text: "开始评估", mode: "followUp" }] } });
    if (path === chatPath + "/messages") {
      const { text, delivery } = req.postDataJSON();
      history.queued.push({ id: 2, kind: "user", text, mode: delivery });
      return route.fulfill({ json: { accepted: true } });
    }
    if (path === chatPath + "/stop") {
      const withdrawn = history.queued.flatMap(item => item.kind === "user" ? [item.text] : []);
      Object.assign(history, { running: false, partial: "", queued: [], failure: "aborted" });
      return route.fulfill({ json: { withdrawn } });
    }
    const asset = files.get(path === "/workspace" ? "index.html" : path.slice(1));
    if (asset) return route.fulfill(asset);
    return route.fulfill({ status: 404, body: "" });
  });
  await serveBrandAssets(page);
});

test("侧栏折叠后保留导航，快捷搜索和历史都能打开同一条会话", async ({ page }) => {
  await page.goto(origin + "/workspace");
  await page.getByRole("button", { name: "收起侧边栏" }).click();
  await page.reload();
  await expect(page.getByRole("button", { name: "展开侧边栏" })).toBeVisible();
  for (const name of ["会话历史", "研究记录", "每日追踪", "数据"]) {
    await expect(page.getByRole("link", { name, exact: true })).toBeVisible();
  }
  await page.keyboard.press("Control+k");
  const search = page.getByRole("dialog");
  await search.getByRole("searchbox").fill("无匹配记录");
  await expect(search.getByText("没有匹配的会话")).toBeVisible();
  await search.getByRole("searchbox").fill("动量");
  await search.getByRole("link", { name: /动量研究/ }).click();
  await expect(page.locator(".console-markdown strong")).toHaveText("研究中");
  await page.getByRole("link", { name: "会话历史" }).click();
  const history = page.getByRole("table", { name: "会话历史" });
  await expect(history.getByRole("link", { name: "动量研究" })).toHaveAttribute("href", "/workspace?chat=c1");
  await history.getByRole("button", { name: "动量研究的操作" }).click();
  await page.getByRole("menuitem", { name: "删除" }).click();
  await expect(page.getByText("还没有会话")).toBeVisible();
});

test("运行中选择 Follow Up，停止后撤回的文字回到输入框", async ({ page }) => {
  await page.goto(origin + "/workspace?chat=c1");
  const editor = page.getByRole("textbox", { name: "消息" });
  await editor.fill("只比较成本");
  await page.getByRole("button", { name: "选择发送方式" }).click();
  await expect(page.getByRole("menuitem", { name: /Steer/ })).toBeEnabled();
  await page.getByRole("menuitem", { name: /Follow Up/ }).click();
  await expect(page.locator(".console-queued")).toContainText("只比较成本");
  await expect(editor).toHaveValue("");
  await page.getByRole("button", { name: "停止", exact: true }).click();
  await expect(editor).toHaveValue("只比较成本");
  await expect(page.locator(".console-queued")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "发送", exact: true })).toBeEnabled();
});

test("刷新后显示服务端已受理而尚未开始的会话", async ({page}) => {
  await page.goto(origin + "/workspace?chat=pending");
  await expect(page.getByRole("status").filter({hasText:"已受理，等待执行"})).toBeVisible();
  await page.reload();
  await expect(page.getByRole("status").filter({hasText:"已受理，等待执行"})).toBeVisible();
  await expect(page.locator(".console-queued")).toContainText("开始评估");
});
