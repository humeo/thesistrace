import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { chromium, expect } from "@playwright/test";
import { preview } from "vite";

// Use the production bundle with an independently sealed Gateway session per browser context.
async function desktop(t) {
  const root = fileURLToPath(new URL("../../",import.meta.url));
  const server = await preview({root,configFile:false,preview:{host:"127.0.0.1",port:0},logLevel:"error"});
  t.after(() => server.close());
  const origin = "http://127.0.0.1:" + server.httpServer.address().port;
  const browser = await chromium.launch();
  t.after(() => browser.close());
  async function device(rest) {
    const context = await browser.newContext({viewport:{width:1440,height:900},locale:"en-US"});
    await context.route(origin + "/api/**",async route => {
      const req = route.request();
      const path = new URL(req.url());
      const response = await rest(path.pathname + path.search,{method:req.method(),body:req.postData()});
      await route.fulfill({status:response.status,headers:Object.fromEntries(response.headers),body:await response.text()});
    });
    return context.newPage();
  }
  return {origin,device};
}

export async function checkPublishedDataDesktop(t,session,version,coverage) {
  const {origin,device}=await desktop(t);
  const page=await device(session);
  await page.goto(origin+"/research");
  await page.getByRole("link",{name:/^(Data|数据)$/}).click();
  await expect(page.getByText(version,{exact:true})).toBeVisible();
  const search=page.getByRole("textbox",{name:/Search fields|搜索字段/});
  await search.fill("close");
  await search.press("Enter");
  const close=page.getByRole("button").filter({has:page.locator("code").filter({hasText:/^close$/})});
  await close.click();
  await expect(page.getByText("after_close",{exact:true})).toBeVisible();
  await expect(page.getByText("CNY/share",{exact:true})).toBeVisible();
  await expect(page.getByText(coverage.available_from+" – "+coverage.available_to,{exact:true})).toBeVisible();
  await expect(page.getByRole("definition").filter({hasText:coverage.published_through}).last()).toBeVisible();
  if(process.env.THESISTRACE_DATA_EVIDENCE) await page.screenshot({path:process.env.THESISTRACE_DATA_EVIDENCE});
  await page.context().close();
}

export async function watchCompletionDesktop(t,session,project,chat,experiment,input) {
  const {origin,device}=await desktop(t);
  const page=await device(session);
  await page.goto(origin+"/workspace?"+new URLSearchParams({project,chat}));
  const cards=page.getByRole("link",{name:new RegExp(experiment)});
  await expect(cards).toHaveCount(1);
  await expect(page.getByText(input.plan.task.signal.universe_ref,{exact:true})).toBeVisible();
  await expect(page.getByText(input.run.data_ref,{exact:true})).toBeVisible();
  await expect(page.getByText(input.run.period.decision_from+" – "+input.run.period.decision_to,{exact:true})).toBeVisible();
  await expect(page.getByText(new RegExp(input.plan.task.metrics[0]))).toBeVisible();
  return async ref=>{
    await expect(cards).toHaveCount(2,{timeout:10000});
    const rows=page.getByRole("listitem").filter({has:page.getByRole("link",{name:new RegExp(experiment)})});
    const original=rows.first().getByRole("link",{name:new RegExp(ref)});
    await expect(original).toBeVisible();
    await expect(rows.first().getByText(input.run.data_ref,{exact:true})).toHaveCount(0);
    await expect(rows.last().getByText(input.run.data_ref,{exact:true})).toBeVisible();
    await page.reload();
    await expect(cards).toHaveCount(2);
    await expect(original).toBeVisible();
    if (process.env.THESISTRACE_COMPLETION_EVIDENCE) await page.screenshot({path:process.env.THESISTRACE_COMPLETION_EVIDENCE});
    await original.click();
    await expect(page.getByText(ref,{exact:true})).toBeVisible();
    await expect(page.getByText("0.9973303670745273",{exact:true})).toBeVisible();
  };
}

export async function checkWorkspaceDesktop(t, firstDevice, secondDevice, resultRef,newerRef) {
  const {origin,device}=await desktop(t);
  const first = await device(firstDevice);
  await first.goto(origin + "/research?report=" + encodeURIComponent(resultRef));
  await first.getByRole("link",{name:/Discuss in workspace|在工作区讨论/}).click();
  await first.getByRole("textbox",{name:/Project name|项目名称/}).fill("桌面验收项目");
  await first.getByRole("button",{name:/Create project|创建项目/}).click();
  await first.getByRole("button",{name:/New conversation|新建对话/}).click();
  await first.getByRole("textbox",{name:/Ask a research question|输入研究问题/}).fill("请解释这份动量报告");
  await first.getByRole("button",{name:/^Send$|^发送$/}).click();
  const reply = first.getByLabel(/Research Agent|研究助手/);
  await expect(reply).toBeVisible();
  const savedReply = await reply.innerText();
  assert.ok(savedReply.trim());
  await first.getByRole("button",{name:/Add report to this conversation|引用到当前对话/}).click();
  const reportCard = {name:/Open report|打开报告/};
  await expect(first.getByRole("link",reportCard)).toBeVisible();
  const location = new URL(first.url());
  assert.ok(location.searchParams.get("chat"));
  location.searchParams.delete("attach");
  await first.context().close();
  const second = await device(secondDevice);
  await second.goto(location.href);
  await expect(second.getByRole("heading",{name:"桌面验收项目"})).toBeVisible();
  await expect(second.getByRole("paragraph").filter({hasText:"请解释这份动量报告"})).toBeVisible();
  await expect(second.getByLabel(/Research Agent|研究助手/)).toHaveText(savedReply);
  if (process.env.THESISTRACE_DESKTOP_EVIDENCE) await second.screenshot({path:process.env.THESISTRACE_DESKTOP_EVIDENCE});
  await second.getByRole("combobox",{name:/Choose a published report|选择已发布的报告/}).click();
  await expect(second.getByRole("option",{name:"20 日动量 · " + resultRef})).toBeVisible();
  await second.getByRole("option",{name:"20 日动量 · " + newerRef}).click();
  await second.getByRole("button",{name:/Add report to this conversation|引用到当前对话/}).click();
  await expect(second.getByRole("link",reportCard)).toHaveCount(2);
  await expect(second.getByRole("link",reportCard).last()).toHaveAttribute("href","/research?report=" + newerRef);
  await second.getByRole("link",reportCard).first().click();
  await expect(second.getByRole("heading",{name:"研究报告"})).toBeVisible();
  await expect(second.getByText(resultRef,{exact:true})).toBeVisible();
  await expect(second.getByText("0.9973303670745273",{exact:true})).toBeVisible();
}

export async function checkOperatorDataDesktop(t,operator) {
  const {origin,device}=await desktop(t);
  const page=await device(operator);
  await page.goto(origin+"/operator/data");
  await page.locator("#operator-market-as-of").fill("2026-08-12");
  await page.locator("form").filter({has:page.locator("#operator-market-as-of")}).locator("button[type=submit]").click();
  await page.getByRole("dialog").locator("button[type=submit]").click();
  const target=page.getByRole("article").filter({hasText:"2026-08-12"});
  await expect(target).toHaveCount(1);
  await target.getByRole("button",{name:/Cancel update|取消更新/}).click();
  await expect(target.getByRole("status")).toHaveText("cancelled");
  await target.getByRole("button",{name:/Retry|重试/}).click();
  await expect(target).toHaveCount(2);
  const published=page.getByRole("article").filter({hasText:"recovered"});
  await published.getByText("financial · succeeded",{exact:true}).click();
  await expect(published.getByText("pending_reports",{exact:true})).toBeVisible();
  if(process.env.THESISTRACE_DATA_EVIDENCE) await page.screenshot({path:process.env.THESISTRACE_DATA_EVIDENCE.replace("published-field","operator-update")});
  await page.context().close();
}
