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
  let nextId = 2;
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
      history.queued.push({ id: nextId++, kind: "user", text, mode: delivery });
      return route.fulfill({ json: { accepted: true } });
    }
    if (path.startsWith(chatPath + "/queue/")) {
      const item = history.queued.find(entry => entry.id === req.postDataJSON().id);
      if (!item || item.kind !== "user") return route.fulfill({status:409});
      if (path.endsWith("/steer")) item.mode = "steer";
      else history.queued = history.queued.filter(entry => entry !== item);
      return route.fulfill({status:204});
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

test("执行中默认排队，停止后撤回的文字回到输入框", async ({ page }) => {
  await page.goto(origin + "/workspace?chat=c1");
  const editor = page.getByRole("textbox", { name: "消息" });
  await editor.fill("只比较成本");
  await page.getByRole("button", {name:"发送",exact:true}).click();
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

test("最近会话的加号打开独立会话，切回原会话恢复草稿", async ({page}) => {
  await page.goto(origin + "/workspace?chat=c1");
  const editor = page.getByRole("textbox", {name:"消息"});
  await editor.fill("先保留这段草稿");
  await page.getByRole("link", {name:"最近会话中新建会话"}).click();
  await expect(page.getByRole("heading", {name:"今天想研究什么？"})).toBeVisible();
  await expect(editor).toHaveValue("");
  await page.getByRole("link", {name:"动量研究",exact:true}).click();
  await expect(editor).toHaveValue("先保留这段草稿");
  await page.reload();
  await expect(editor).toHaveValue("先保留这段草稿");
});

test("从会话菜单查看更早消息，在原位展开过程后回到最新", async ({page}) => {
  const messages: History["messages"] = Array.from({length:36}, (_,index) => ({
    id:index+4, kind:"assistant", text:"研究记录 " + (index+4),
  }));
  const first: History["messages"] = [
    {id:1,kind:"user",text:"第一条提问"},
    {id:2,kind:"activity",call_id:"docs",name:"read_result",status:"done",output:"已读取两份官方文档"},
    {id:3,kind:"assistant",text:"第一条答复"},
  ];
  await page.route(url=>url.pathname===chatPath,route=>{
    const earlier=new URL(route.request().url()).searchParams.has("before");
    return route.fulfill({json:{id:"c1",last_entry:39,messages:earlier ? first : messages,
      before:earlier ? null : 4,running:false,partial:"",activities:[],queued:[],awaiting_completion:false,failure:null,can_continue:false}});
  });
  await page.goto(origin+"/workspace?chat=c1");
  await expect(page.getByText("研究记录 39",{exact:true})).toBeInViewport();
  await page.getByRole("button",{name:"会话操作"}).click();
  await page.getByRole("menuitem",{name:"查看更早消息"}).click();
  await expect(page.getByText("第一条提问")).toBeInViewport();
  const trigger=page.getByRole("button",{name:"执行过程"});
  await expect(trigger).toHaveAttribute("aria-expanded","false");
  await trigger.click();
  await expect(page.getByText("已读取两份官方文档")).toBeInViewport();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await trigger.click();
  await expect(page.getByText("已读取两份官方文档")).toBeHidden();
  await page.getByRole("button",{name:"回到最新"}).click();
  await expect(page.getByText("研究记录 39",{exact:true})).toBeInViewport();
});

test("两条排队消息可分别编辑、重排、Steer 和撤回",async ({page},info)=>{
  await page.goto(origin+"/workspace?chat=c1");
  const editor=page.getByRole("textbox",{name:"消息"});
  const rows=page.locator(".console-queued");
  for (const text of ["第一条","第二条"]) {
    await editor.fill(text);
    await editor.press("Enter");
    await expect(editor).toHaveValue("");
  }
  await expect(rows).toHaveCount(2);
  await page.screenshot({path:info.outputPath("two-queued-messages.png")});
  await rows.first().getByRole("button",{name:"排队消息操作"}).click();
  await page.getByRole("menuitem",{name:"移回输入框编辑"}).click();
  await expect(editor).toHaveValue("第一条");
  await editor.press("Enter");
  await expect(rows.nth(1)).toContainText("第一条");
  await rows.first().getByRole("button",{name:"补充当前任务"}).click();
  await expect(rows).toHaveCount(1);
  await expect(rows).toContainText("第一条");
  await rows.getByRole("button",{name:"撤回这条消息"}).click();
  await expect(rows).toHaveCount(0);
});

test("首次进入保留项目与最近会话的入口，并对齐桌面设计稿",async({page},info)=>{
  await page.setViewportSize({width:1440,height:916});
  await page.route("**/api/workspace/conversations",route=>route.fulfill({json:{items:[]}}));
  await page.goto(origin+"/workspace");
  const plus=page.getByRole("link",{name:"最近会话中新建会话"});
  const project=page.getByRole("button",{name:"新建项目"});
  const composer=page.locator(".console-composer");
  await expect(plus).toBeVisible();await expect(project).toBeVisible();
  await expect(page.getByRole("button",{name:"发送",exact:true})).toBeDisabled();
  await expect(page.locator('[data-slot="sidebar-menu-button"]')).toHaveCount(5);
  await expect(composer).toBeVisible();
  const rect=await composer.boundingBox();
  expect(rect?.width).toBe(768);expect(rect?.x).toBe(470);expect(Math.abs(rect!.y-365)).toBeLessThanOrEqual(2);
  expect(rect?.height).toBe(106);
  const [a,b]=await Promise.all([project.boundingBox(),plus.boundingBox()]);
  expect(a!.x).toBe(b!.x);expect(b!.width).toBe(32);expect(b!.y-a!.y).toBe(40);
  await page.screenshot({path:info.outputPath("first-visit.png")});
  await plus.click();
  await expect(page.getByRole("heading",{name:"今天想研究什么？"})).toBeVisible();
  await project.click();
  await expect(page.getByRole("dialog",{name:"创建项目"})).toBeVisible();
});

test("添加材料支持粘贴、拖放、重试和逐个移除，CSV 可预览",async({page},info)=>{
  const csv='条件,要求\n部署,"单机,原型"';
  let attempts=0;
  const png={id:"picture",name:"chart.png",type:"image/png",size:68};
  const file={id:"table",name:"conditions.csv",type:"text/csv",size:48};
  await page.route("**/api/workspace/chat-materials?*",route=>{
    const image=new URL(route.request().url()).searchParams.get("name")==="chart.png";
    if(!image && !attempts++)return route.fulfill({status:503});
    return route.fulfill({status:201,json:image?png:file});
  });
  await page.route("**/chat-materials/table",route=>route.fulfill({contentType:"text/plain",body:csv}));
  await page.route("**/chat-materials/picture",route=>route.fulfill({contentType:"image/png",body:Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4n2YMAAQAAZnapz5oAAAAAElFTkSuQmCC","base64")}));
  await page.goto(origin+"/workspace");
  await page.getByRole("button",{name:"添加材料"}).click();
  await expect(page.getByRole("menuitem",{name:"添加图片"})).toBeVisible();
  const choosing=page.waitForEvent("filechooser");
  await page.getByRole("menuitem",{name:"上传文件"}).click();
  await (await choosing).setFiles({name:file.name,mimeType:file.type,buffer:Buffer.from(csv)});
  await expect(page.getByText("上传失败",{exact:true})).toBeVisible();
  await page.getByRole("button",{name:"重试"}).click();
  await page.getByRole("button",{name:"预览 conditions.csv"}).click();
  await expect(page.getByRole("cell",{name:"单机,原型"})).toBeVisible();
  await page.getByRole("button",{name:"关闭预览"}).click();
  const editor=page.getByRole("textbox",{name:"消息"});
  await editor.evaluate(el=>{
    const data=new DataTransfer();data.items.add(new File(["png"],"chart.png",{type:"image/png"}));
    el.dispatchEvent(new ClipboardEvent("paste",{bubbles:true,clipboardData:data}));
  });
  await expect(page.getByRole("button",{name:"预览 chart.png"})).toBeEnabled();
  await page.reload();
  await expect(page.getByRole("button",{name:"预览 chart.png"})).toBeEnabled();
  await page.getByRole("button",{name:"移除 chart.png"}).click();
  await editor.evaluate(el=>{
    const data=new DataTransfer();data.items.add(new File(["png"],"chart.png",{type:"image/png"}));
    el.dispatchEvent(new DragEvent("drop",{bubbles:true,dataTransfer:data}));
  });
  await expect(page.getByRole("button",{name:"预览 chart.png"})).toBeEnabled();
  await page.screenshot({path:info.outputPath("attachments.png")});
  await page.getByRole("button",{name:"移除 conditions.csv"}).click();
  await page.getByRole("button",{name:"移除 chart.png"}).click();
  await expect(page.getByRole("button",{name:"发送",exact:true})).toBeDisabled();
});
