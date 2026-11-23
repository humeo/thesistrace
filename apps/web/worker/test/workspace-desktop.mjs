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
      const key=await req.headerValue("Idempotency-Key");
      const response = await rest(path.pathname + path.search,{method:req.method(),body:req.postData(),
        ...(key && {headers:{"Idempotency-Key":key}})});
      await route.fulfill({status:response.status,headers:Object.fromEntries(response.headers),body:await response.text()});
    });
    return context.newPage();
  }
  return {origin,device};
}

export async function checkBatchDesktop(t,session,project,chat,summary){
  const {origin,device}=await desktop(t);
  const page=await device(session);
  await page.goto(origin+"/workspace?"+new URLSearchParams({project,chat}));
  const control=page.getByRole("button",{name:/Batch members|批次成员/}).last();
  await control.click();
  const succeeded=summary.items.find(item=>item.state==="succeeded");
  const link=page.getByRole("link",{name:succeeded.item_key,exact:true}).last();
  await expect(link).toHaveAttribute("href","/research?report="+succeeded.result_ref);
  await expect(page.getByText("The data snapshot could not be verified",{exact:false}).first()).toBeVisible();
  await expect(page.getByText("The available history is too short",{exact:false}).first()).toBeVisible();
  const old=page.getByRole("link",{name:new RegExp(summary.batch_id)}).first();
  await expect(old).toHaveAttribute("href","/research?batch="+summary.batch_id);
  await old.click();
  await page.evaluate(()=>localStorage.setItem("quantgrove.interface-language","zh-CN"));
  await page.reload();
  await page.getByRole("button",{name:"批次成员"}).click();
  await expect(page.getByText("数据快照校验失败",{exact:false}).first()).toBeVisible();
  await expect(page.getByText("计算所需的历史数据不足",{exact:false}).first()).toBeVisible();
  await page.screenshot({path:".local/issue-11/batch-summary.png"});
  await link.click();
  await expect(page).toHaveURL(new RegExp(succeeded.result_ref+"$"));
}

export async function checkRankingDesktop(t,session){
  const {origin,device}=await desktop(t);
  const page=await device(session);
  await page.goto(origin+"/research");
  await page.getByRole("combobox",{name:/Order records|记录排序/}).click();
  await page.getByRole("option",{name:"Rank IC"}).click();
  const winner=page.getByRole("row").filter({hasText:"factor-001"});
  await expect(winner.getByRole("cell",{name:"0.08",exact:true})).toBeVisible();
  await expect(winner.getByText("2025-01-02 – 2025-06-30")).toBeVisible();
  await page.screenshot({path:".local/issue-06/ranking.png"});
  await winner.getByRole("link").click();
  await expect(page.getByRole("cell",{name:"0.08",exact:true})).toBeVisible();
  await page.goto(origin+"/research");
  const search=page.getByRole("textbox",{name:/Search names|搜索名称/});
  await search.fill("中期溢价");await search.press("Enter");
  await expect(winner).toBeVisible();
  await page.getByRole("button",{name:/New folder|新建文件夹/}).click();
  const dialog=page.getByRole("dialog");
  await dialog.getByRole("textbox").fill("桌面研究");
  await dialog.getByRole("button",{name:/Save|保存/}).click();
  await expect(dialog).toHaveCount(0);
  await winner.getByRole("button",{name:/Organize|整理/}).click();
  assert.equal((await session("/api/experiments/factor-001",{method:"PATCH",body:JSON.stringify({
    request_id:"second-device-note",name:"新名称",hypothesis:"中期溢价，已复核",
  })})).status,200);
  await dialog.getByRole("combobox",{name:/Folder|文件夹/}).click();
  await page.getByRole("option",{name:"桌面研究"}).click();
  await dialog.getByRole("button",{name:/Save|保存/}).click();
  await expect(dialog).toHaveCount(0);
  await expect(winner.getByRole("cell",{name:"桌面研究",exact:true})).toBeVisible();
  assert.equal((await (await session("/api/experiments/factor-001")).json()).hypothesis,"中期溢价，已复核");
  await expect(winner.getByRole("link",{name:"新名称"})).toBeVisible();
  const picker=page.getByRole("button",{name:/^(Folder|文件夹)$/});
  await picker.click();
  const actions=page.getByRole("menuitem",{name:/桌面研究.*(actions|操作)|桌面研究.*菜单/i});
  await actions.click();
  await page.getByRole("menuitem",{name:/Rename Folder|重命名文件夹|重命名|改名/i}).click();
  await dialog.getByRole("textbox").fill("桌面归档");
  await dialog.getByRole("button",{name:/Save|保存/}).click();
  await expect(dialog).toHaveCount(0);
  await expect(picker).toHaveText(/All folders|全部文件夹/);
  await expect(winner.getByRole("cell",{name:"桌面归档",exact:true})).toBeVisible();
}

export async function checkEvidenceDesktop(t,session,ref){
  const {origin,device}=await desktop(t);
  const page=await device(session);
  await page.goto(origin+"/research?report="+ref);
  await page.getByRole("combobox",{name:"结果表"}).click();
  await page.getByRole("option",{name:"factor_samples"}).click();
  await page.getByRole("textbox",{name:/Security|证券/}).fill("A02");
  const date=page.getByRole("textbox",{name:/Trading date|交易日/});
  await date.fill("2025-02-31");
  await page.getByRole("button",{name:/Apply filters|应用筛选/}).click();
  await expect(date).toHaveAttribute("aria-invalid","true");
  await date.fill("2025-09-01");
  await page.getByRole("button",{name:/Apply filters|应用筛选/}).click();
  await expect(page.getByRole("cell",{name:"A02",exact:true})).toBeVisible();
  await expect(page.getByRole("cell",{name:"A01",exact:true})).toHaveCount(0);
  await page.screenshot({path:".local/issue-07/score-table.png"});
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

export async function checkTrackingDesktop(t,session,id,through){
  const {origin,device}=await desktop(t),page=await device(session);
  await page.goto(origin+"/daily-tracks");await page.getByRole("link",{name:new RegExp(id)}).click();
  await expect(page.getByText(/No initial holdings|初始空仓/)).toBeVisible();
  await expect(page.getByRole("status").filter({hasText:through})).toContainText("equity.adjustment_factor");
  for(let i=0;i<2;i++){
    await expect(page.getByRole("link",{name:through,exact:true})).toBeVisible();
    await page.reload();
  }
  await page.getByRole("link",{name:through,exact:true}).click();
  await expect(page.getByRole("combobox")).toBeVisible();
  await page.screenshot({path:".local/issue-13/published-track.png"});
}

export async function checkFactorBacktestDesktop(t,session,reference,other,derived,thread){
  const {origin,device}=await desktop(t);
  const page=await device(session);
  const factorAction=/Backtest this factor|用这个因子回测/;
  await page.goto(origin+"/research?"+new URLSearchParams({report:reference}));
  await page.getByRole("button",{name:factorAction}).click();
  await expect(page).toHaveURL(/\/workspace\?.*chat=/);
  await expect(page.getByText(/Factor selected for backtest|已选回测因子/)).toBeVisible();
  const original=origin+"/workspace?"+new URLSearchParams(thread);
  await page.goto(original);
  const actions=page.getByRole("button",{name:factorAction});
  await expect(actions).toHaveCount(2);
  const sources=page.getByText(/Factor selected for backtest|已选回测因子/);
  let before=await sources.count();
  for(const [index,ref] of [[0,reference],[1,other],[0,reference]]){
    await actions.nth(index).click();
    await expect(sources).toHaveCount(++before);
    await expect(sources.last()).toHaveAttribute("href","/research?"+new URLSearchParams({report:ref}));
  }
  await expect(page).toHaveURL(original);
  await page.screenshot({path:".local/issue-09/factor-backtest.png"});
  await page.goto(origin+"/research?"+new URLSearchParams({experiment:derived}));
  await expect(page.getByText("1000000.00 CNY")).toBeVisible();
  await page.getByRole("link",{name:reference,exact:true}).click();
  await expect(page).toHaveURL(origin+"/research?"+new URLSearchParams({report:reference}));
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
