import assert from "node:assert/strict";
import {join} from "node:path";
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
      const response = await rest(path.pathname + path.search,{method:req.method(),body:req.postDataBuffer(),
        ...(key && {headers:{"Idempotency-Key":key}})});
      await route.fulfill({status:response.status,headers:Object.fromEntries(response.headers),body:Buffer.from(await response.arrayBuffer())});
    });
    await context.routeWebSocket(/\/api\/workspace\/projects\/[^/]+\/conversations\/[^/]+\/live$/,async client=>{
      const upgrade=await rest(new URL(client.url()).pathname,{headers:{Upgrade:"websocket"}});
      if (upgrade.status!==101 || !upgrade.webSocket) {
        await client.close({code:1011,reason:"Upgrade failed"});
        return;
      }
      const upstream=upgrade.webSocket;
      upstream.addEventListener("message",event=>client.send(event.data));
      upstream.addEventListener("close",()=>void client.close());
      client.onClose(()=>{if(upstream.readyState===1)upstream.close(1000,"Browser closed");});
      upstream.accept();
    });
    return context.newPage();
  }
  return {origin,device};
}

export async function checkQueuedExperimentData(t,session,id){
  const {origin,device}=await desktop(t);
  const page=await device(session);
  await page.goto(origin+"/research?"+new URLSearchParams({experiment:id}));
  await page.getByRole("tab",{name:"研究设置"}).click();
  await expect(page.getByText("开跑时选择最新可用行情",{exact:true})).toBeVisible();
  await page.context().close();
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
  await expect(page.getByText("数据快照校验失败",{exact:false}).first()).toBeVisible();
  await expect(page.getByText("计算所需的历史数据不足",{exact:false}).first()).toBeVisible();
  const old=page.getByRole("link",{name:new RegExp(summary.batch_id)}).first();
  await expect(old).toHaveAttribute("href","/research?batch="+summary.batch_id);
  await old.click();
  await page.reload();
  await page.getByRole("button",{name:"批次成员"}).click();
  await expect(page.getByText("数据快照校验失败",{exact:false}).first()).toBeVisible();
  await expect(page.getByText("计算所需的历史数据不足",{exact:false}).first()).toBeVisible();
  await page.screenshot({path:join(process.env.THESISTRACE_TEST_EVIDENCE_DIR ?? ".local/issue-11", "batch-summary.png")});
  await link.click();
  await expect(page).toHaveURL(new RegExp(succeeded.result_ref+"$"));
}

export async function checkRankingDesktop(t,session){
  const {origin,device}=await desktop(t);
  const page=await device(session);
  await page.goto(origin+"/research");
  await page.getByRole("combobox",{name:/Order records|记录排序/}).click();
  await page.getByRole("option",{name:"Rank IC 从高到低"}).click();
  const winner=page.getByRole("row").filter({has:page.locator('a[href="/research?report=R1"],a[href^="/research?report=R1&"]')});
  await expect(winner.getByRole("cell",{name:/Rank IC\s+\+0\.080/})).toBeVisible();
  await expect(winner.getByText("2025-01-02 – 2025-06-30")).toBeVisible();
  await page.screenshot({path:join(process.env.THESISTRACE_TEST_EVIDENCE_DIR ?? ".local/issue-06", "ranking.png")});
  await winner.getByRole("link").click();
  await expect(page.getByText("0.0800",{exact:true}).first()).toBeVisible();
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

export async function checkHistoricalStrategy(t,session,manifest,annualReturn) {
  const {origin,device}=await desktop(t);
  const page=await device(session);
  const url=origin+"/research?"+new URLSearchParams({report:manifest.result_ref});
  await page.goto(url);
  const annual=page.locator("dl div").filter({has:page.getByText("策略年化收益",{exact:true})});
  await expect(annual.locator("dd")).toHaveText(annualReturn==null?"—":annualReturn.toLocaleString("zh-CN",{style:"percent",minimumFractionDigits:2,maximumFractionDigits:2}));
  await expect(page.getByRole("img",{name:"策略与沪深 300 累计收益"})).toBeVisible();
  await page.getByRole("tab",{name:"研究设置"}).click();
  await expect(page.getByRole("heading",{name:"组合构建"})).toBeVisible();
  await expect(page.getByText("cn_a_commission_3bp_v1",{exact:true})).toBeVisible();
  await page.getByRole("tab",{name:"数据明细"}).click();
  await page.getByRole("button",{name:"期末持仓"}).click();
  await expect(page.getByRole("cell",{name:"000001.SZ",exact:true})).toBeVisible();
  await expect(page.getByRole("heading",{name:"结算账户"})).toBeVisible();
  await page.getByRole("button",{name:"执行事件"}).click();
  await expect(page.getByRole("cell",{name:"已成交",exact:true})).toBeVisible();
  await expect(page.getByText(/发布后保留 7 天/)).toBeVisible();
  const asset=page.getByRole("textbox",{name:/Security|证券/});
  await asset.fill("000999.SZ");
  await page.getByRole("button",{name:/Apply filters|应用筛选/}).click();
  await expect(page.getByText("当前条件下没有记录。")).toBeVisible();
  return async()=>{
    await page.reload();
    await page.getByRole("tab",{name:"数据明细"}).click();
    await page.getByRole("button",{name:"执行事件"}).click();
    await expect(page.getByText(/执行事件已到期/)).toBeVisible();
    await page.context().close();
  };
}

export async function checkHistoricalFactor(t,session,resultRef) {
  const {origin,device}=await desktop(t);
  const page=await device(session);
  await page.goto(origin+"/research?"+new URLSearchParams({report:resultRef}));
  await expect(page.getByRole("img",{name:"每日 Rank IC"})).toBeVisible();
  await expect(page.getByRole("img",{name:"区间五分组收益"})).toBeVisible();
  await page.getByRole("button",{name:"20 日",exact:true}).click();
  const paired=page.locator(".console-metrics div").filter({has:page.getByText("配对样本（股 · 日）",{exact:true})});
  await expect(paired.locator("dd")).toHaveText("0");
  await page.getByRole("tab",{name:"研究设置"}).click();
  await expect(page.getByRole("heading",{name:"因子信号"})).toBeVisible();
  await expect(page.getByText("1、5、20 个交易日",{exact:true})).toBeVisible();
  await page.getByRole("tab",{name:"数据明细"}).click();
  await page.getByRole("button",{name:"样本覆盖"}).click();
  const five=page.getByRole("row").filter({has:page.getByRole("cell",{name:"5 日",exact:true})});
  await expect(five.getByRole("cell").last()).toHaveText("30");
  await page.getByRole("button",{name:"五分组收益"}).click();
  await expect(page.getByRole("cell",{name:"Q5",exact:true})).toHaveCount(3);
  await expect(page.getByRole("button",{name:/逐股样本|缺失原因/})).toHaveCount(0);
  await page.context().close();
}

export async function checkDataBeforePublication(t,session){
  const {origin,device}=await desktop(t);
  const page=await device(session);
  await page.goto(origin+"/data");
  await expect(page.getByText("当前可用 0 / 226",{exact:true})).toBeVisible();
  await page.getByRole("textbox",{name:"搜索字段"}).fill("复权开盘价");
  await page.getByRole("link",{name:"复权开盘价",exact:true}).click();
  await expect(page.getByRole("heading",{name:"复权开盘价"})).toBeVisible();
  await expect(page.locator("dl").getByText("尚无覆盖",{exact:true})).toHaveCount(3);
  await page.context().close();
}

export async function checkPublishedDataDesktop(t,session,version,coverage) {
  const {origin,device}=await desktop(t);
  const page=await device(session);
  await page.goto(origin+"/research");
  await page.getByRole("link",{name:/^(Data|数据)$/}).click();
  await expect(page.getByText("最新可用交易日")).toBeVisible();
  await expect(page.getByText(version,{exact:true})).toHaveCount(0);
  const search=page.getByRole("textbox",{name:"搜索字段"});
  await search.fill("收盘价");
  await page.getByRole("button",{name:"刷新",exact:true}).click();
  await expect(search).toHaveValue("收盘价");
  await page.getByRole("link",{name:"复权收盘价",exact:true}).click();
  const facts=page.locator("dl");
  await expect(facts.getByText("close",{exact:true})).toBeVisible();
  await expect(facts.getByText("收盘后",{exact:true})).toBeVisible();
  await expect(facts.getByText("元/股",{exact:true})).toBeVisible();
  await expect(facts.getByText(coverage.available_from+" — "+coverage.available_to,{exact:true})).toBeVisible();
  await expect(facts.getByText(coverage.published_through,{exact:true})).toBeVisible();
  await page.getByRole("link",{name:"字段目录",exact:true}).click();
  await expect(search).toHaveValue("收盘价");
  await page.getByRole("link",{name:"研究参考数据",exact:true}).click();
  await expect(page.getByRole("heading",{name:"研究参考数据"})).toBeVisible();
  await expect(page.getByText("基准指数",{exact:true})).toBeVisible();
  if(process.env.THESISTRACE_DATA_EVIDENCE) await page.screenshot({path:process.env.THESISTRACE_DATA_EVIDENCE});
  await page.context().close();
}

export async function checkTrackingDesktop(t,session,id,through){
  const {origin,device}=await desktop(t),page=await device(session);
  await page.goto(origin+"/daily-tracks");
  const table=page.getByRole("table",{name:"追踪策略"});
  const strategy=table.getByRole("link",{name:"000001.SZ 定额买入策略"});
  await expect(strategy).toBeVisible();
  await page.getByRole("textbox",{name:"搜索策略名称"}).fill("000001");
  await page.getByRole("combobox",{name:"追踪排序"}).click();
  await page.getByRole("option",{name:"累计收益最高"}).click();
  await page.getByRole("button",{name:"刷新列表"}).click();
  await expect(page.getByText("已刷新追踪列表")).toBeVisible();
  await page.getByRole("button",{name:"指标说明"}).click();
  await expect(page.getByRole("dialog").getByText(/相对前一交易日/)).toBeVisible();
  await page.keyboard.press("Escape");
  await strategy.click();
  await expect(page.getByText(/初始空仓/)).toBeVisible();
  await expect(page.getByRole("status").filter({hasText:through})).toContainText("equity.adjustment_factor");
  await page.getByRole("button",{name:"停止追踪"}).click();
  await page.getByRole("dialog").getByRole("button",{name:"取消"}).click();
  for(let i=0;i<2;i++){
    await expect(page.getByRole("link",{name:through,exact:true})).toBeVisible();
    await page.reload();
  }
  await page.getByRole("link",{name:through,exact:true}).click();
  await expect(page.getByRole("heading",{name:"追踪报告"})).toBeVisible();
  await expect(page.getByText("本期累计收益",{exact:true})).toBeVisible();
  await expect(page.getByText("截至 "+through+" 收盘",{exact:true})).toBeVisible();
  await page.screenshot({path:join(process.env.THESISTRACE_TEST_EVIDENCE_DIR ?? ".local/issue-13", "published-track.png")});
}

export async function checkFactorBacktestDesktop(t,session,reference,other,derived,thread){
  const {origin,device}=await desktop(t);
  const page=await device(session);
  const factorAction=/Backtest this factor|用这个因子回测/;
  await page.goto(origin+"/research?"+new URLSearchParams({report:reference}));
  await page.getByRole("button",{name:factorAction}).click();
  await expect(page).toHaveURL(/\/workspace\?chat=/);
  await expect(page.getByRole("link",{name:/回测来源 ·/})).toBeVisible();
  await expect(page.getByText("开跑时使用当前行情",{exact:true})).toBeVisible();
  const original=origin+"/workspace?"+new URLSearchParams(thread);
  await page.goto(original);
  const actions=page.getByRole("button",{name:factorAction});
  await expect(actions).toHaveCount(2);
  const sources=page.getByRole("link",{name:/回测来源 ·/});
  let before=await sources.count();
  for(const [index,ref] of [[0,reference],[1,other],[0,reference]]){
    await actions.nth(index).click();
    await expect(sources).toHaveCount(++before);
    await expect(sources.last()).toHaveAttribute("href","/research?"+new URLSearchParams({report:ref}));
  }
  await expect(page).toHaveURL(original);
  await page.screenshot({path:join(process.env.THESISTRACE_TEST_EVIDENCE_DIR ?? ".local/issue-09", "factor-backtest.png")});
  await page.goto(origin+"/research?"+new URLSearchParams({experiment:derived}));
  await page.getByRole("tab",{name:"研究设置"}).click();
  await expect(page.getByText("1000000.00 CNY")).toBeVisible();
  await page.getByRole("link",{name:"来源实验报告",exact:true}).click();
  await expect(page).toHaveURL(origin+"/research?"+new URLSearchParams({report:reference}));
}

export async function watchCompletionDesktop(t,session,project,chat,experiment,input,dataRef) {
  const {origin,device}=await desktop(t);
  const page=await device(session);
  await page.goto(origin+"/workspace?"+new URLSearchParams({project,chat}));
  const cards=page.getByRole("link",{name:new RegExp(experiment)});
  await expect(cards).toHaveCount(1);
  await expect(page.getByText(input.plan.task.signal.universe_ref,{exact:true})).toBeVisible();
  await expect(page.getByText(dataRef,{exact:true})).toBeVisible();
  await expect(page.getByText(input.run.period.decision_from+" – "+input.run.period.decision_to,{exact:true})).toBeVisible();
  await expect(page.getByText(new RegExp(input.plan.task.metrics[0]))).toBeVisible();
  return async ref=>{
    await expect(cards).toHaveCount(2,{timeout:10000});
    const rows=page.locator(".console-result-card").filter({has:page.getByRole("link",{name:new RegExp(experiment)})});
    const original=rows.first().getByRole("link",{name:/Open report|打开报告/});
    await expect(original).toHaveAttribute("href","/research?report="+ref);
    await expect(original).toBeVisible();
    await expect(rows.first().getByText(dataRef,{exact:true})).toHaveCount(0);
    await expect(rows.last().getByText(dataRef,{exact:true})).toBeVisible();
    await page.reload();
    await expect(cards).toHaveCount(2);
    await expect(original).toBeVisible();
    if (process.env.THESISTRACE_COMPLETION_EVIDENCE) await page.screenshot({path:process.env.THESISTRACE_COMPLETION_EVIDENCE});
    await original.click();
    await expect(page.getByRole("tab",{name:"结果概览"})).toBeVisible();
    await expect(page.getByText("0.9973",{exact:true}).first()).toBeVisible();
  };
}

export async function checkWorkspaceDesktop(t, firstDevice, secondDevice, resultRef,newerRef) {
  const {origin,device}=await desktop(t);
  const first = await device(firstDevice);
  await first.goto(origin + "/research?report=" + encodeURIComponent(resultRef));
  await first.getByRole("link",{name:/Discuss in workspace|在工作区讨论/}).click();
  await expect(first.getByRole("heading",{name:"今天想研究什么？"})).toBeVisible();
  await expect(first.getByText("引用报告 · "+resultRef)).toBeVisible();
  const list=async()=> (await (await firstDevice("/api/workspace/conversations")).json()).items;
  const before=(await list()).length;
  await first.getByRole("textbox",{name:"消息",exact:true}).fill("请解释这份动量报告");
  assert.equal((await list()).length,before);
  await first.getByRole("button",{name:"发送",exact:true}).click();
  const reply=first.locator(".console-markdown").last();
  await expect(reply).toBeVisible();
  const savedReply=await reply.innerText();
  assert.ok(savedReply.trim());
  const reportCard={name:/查看报告 ·/};
  await expect(first.getByRole("link",reportCard)).toHaveCount(1);
  const location=new URL(first.url());
  assert.ok(location.searchParams.get("chat"));
  assert.equal(location.searchParams.get("project"),null);
  assert.equal((await list()).length,before+1);
  await first.context().close();
  const second=await device(secondDevice);
  await second.goto(location.href);
  await expect(second.getByText("请解释这份动量报告",{exact:true}).last()).toBeVisible();
  await expect(second.locator(".console-markdown").last()).toHaveText(savedReply);
  if (process.env.THESISTRACE_DESKTOP_EVIDENCE) await second.screenshot({path:process.env.THESISTRACE_DESKTOP_EVIDENCE});
  await second.getByRole("button",{name:"添加材料",exact:true}).click();
  await second.getByRole("menuitem",{name:"引用研究报告",exact:true}).click();
  await second.getByRole("button",{name:"20 日动量 · "+newerRef,exact:true}).click();
  await expect(second.getByRole("link",reportCard)).toHaveCount(2);
  await expect(second.getByRole("link",reportCard).last()).toHaveAttribute("href","/research?report=" + newerRef);
  await second.getByRole("link",reportCard).first().click();
  await expect(second.getByRole("heading",{name:"研究报告"})).toBeVisible();
  await expect(second.getByRole("tab",{name:"结果概览"})).toHaveAttribute("aria-selected","true");
  await expect(second.getByText("0.9973",{exact:true}).first()).toBeVisible();
  await expect(second.getByRole("img",{name:"每日 Rank IC"})).toBeVisible();
  await second.getByRole("tab",{name:"研究设置"}).click();
  await expect(second.getByText(resultRef,{exact:true})).toBeVisible();
  await second.getByRole("link",{name:"会话历史",exact:true}).click();
  await expect(second.getByRole("table",{name:"会话历史"}).getByRole("columnheader",{name:"最近活动"})).toBeVisible();
  const account=second.getByRole("button",{name:"个人账户",exact:true});
  await account.click();
  await second.getByRole("button",{name:"账户资料",exact:true}).click();
  const profile=second.getByRole("dialog",{name:"账户资料"});
  await expect(profile.getByText("user_researcher@example.test",{exact:true})).toBeVisible();
  await profile.getByRole("button",{name:"完成"}).click();
  await account.click();
  await second.getByRole("button",{name:"订阅与价格",exact:true}).click();
  const plans=second.getByRole("dialog",{name:"订阅与价格"});
  await expect(plans.getByText("US$20 / 月",{exact:true})).toBeVisible();
  await plans.getByRole("button",{name:"完成"}).click();
}

export async function checkFindingsDesktop(t,session,id,ref){
  const {origin,device}=await desktop(t),page=await device(session);
  await page.goto(origin+"/workspace?"+new URLSearchParams({chat:id}));
  await expect(page.getByRole("heading",{name:"五日动量",exact:true})).toBeVisible();
  await expect(page.getByRole("table",{name:"预测周期比较"}).getByRole("cell",{name:"5 日",exact:true})).toBeVisible();
  await expect(page.getByRole("link",{name:"研究报告",exact:true})).toHaveAttribute("href","/research?report="+ref);
  await page.reload();
  await expect(page.getByRole("heading",{name:"来源",exact:true})).toBeVisible();
  await page.context().close();
}

export async function answerOperationDesktop(t,session,id,choice){
  const {origin,device}=await desktop(t);
  const page=await device(session);
  await page.goto(origin+"/workspace?"+new URLSearchParams({chat:id}));
  await expect(page.getByRole("img",{name:"待确认"})).toBeVisible();
  await page.reload();
  await page.getByRole("button",{name:choice==="allow"?"允许本次":"拒绝",exact:true}).click();
  await expect(page.getByText(choice==="allow"?"已允许本次操作":"已拒绝本次操作",{exact:true})).toBeVisible();
  await page.context().close();
}

export async function checkMessageVersionsDesktop(t,session,originalId,editedId) {
  const {origin,device}=await desktop(t);
  const page=await device(session);
  await page.context().grantPermissions(["clipboard-read","clipboard-write"]);
  await page.goto(origin+"/workspace?chat="+editedId);
  await page.getByRole("button",{name:"预览 conditions.csv"}).click();
  await expect(page.getByRole("cell",{name:"单机"})).toBeVisible();
  await page.getByRole("button",{name:"关闭预览"}).click();
  await page.getByRole("link",{name:"上一版"}).click();
  await expect(page).toHaveURL(origin+"/workspace?chat="+originalId);
  const user=page.locator('[data-slot="message"][data-align="end"]').first();
  await expect(user).toContainText("查看材料");
  await user.getByRole("button",{name:"消息操作"}).click();
  await page.getByRole("menuitem",{name:"复制消息链接"}).click();
  const anchor=await page.evaluate(()=>navigator.clipboard.readText());
  assert.ok(anchor.startsWith(page.url()+"#message-"));
  await page.goto(anchor);
  await expect(user).toBeInViewport();
  await page.getByRole("button",{name:"复制",exact:true}).click();
  assert.equal(await page.evaluate(()=>navigator.clipboard.readText()),"收到文件内容与原图");
  await user.getByRole("button",{name:"编辑消息"}).click();
  await page.getByRole("textbox",{name:"编辑消息"}).fill("只看恢复流程");
  await page.getByRole("button",{name:"发送修改"}).click();
  await expect(page.getByText("3 / 3",{exact:true})).toBeVisible();
  await expect(page.locator('[data-slot="message"][data-align="end"]').first()).toContainText("只看恢复流程");
  await page.getByRole("link",{name:"上一版"}).click();
  await expect(page).toHaveURL(origin+"/workspace?chat="+editedId);
  await expect(page.getByText("2 / 3",{exact:true})).toBeVisible();
  await page.reload();
  await expect(page.getByText("再比较备份方式",{exact:true})).toBeVisible();
  await page.getByRole("link",{name:"最近会话中新建会话"}).click();
  await page.getByRole("button",{name:"新建项目"}).click();
  const dialog=page.getByRole("dialog",{name:"创建项目"});
  await dialog.getByRole("textbox",{name:"项目名称"}).fill("验收项目");
  await dialog.getByRole("button",{name:"创建",exact:true}).click();
  await expect(page.getByText("在这里新建的会话都会保存在「验收项目」中。")).toBeVisible();
  await page.getByRole("link",{name:"项目指令"}).click();
  await page.getByRole("textbox",{name:"共同指令"}).fill("报告中列出来源");
  await page.getByRole("button",{name:"保存指令"}).click();
  await page.getByRole("link",{name:"项目指令"}).click();
  await expect(page.getByRole("textbox",{name:"共同指令"})).toHaveValue("报告中列出来源");
  await page.getByRole("button",{name:"取消"}).click();
  await page.locator("main").getByRole("link",{name:"新建会话"}).click();
  await expect(page.getByRole("heading",{name:"在这个项目里研究什么？"})).toBeVisible();
  const upload=page.waitForEvent("filechooser");
  await page.getByRole("button",{name:"添加材料"}).click();
  await page.getByRole("menuitem",{name:"上传文件"}).click();
  await (await upload).setFiles({name:"首条.csv",mimeType:"text/csv",buffer:Buffer.from("条件,数量\n单机,1")});
  await page.getByRole("button",{name:"发送",exact:true}).click();
  await expect(page.locator('[data-slot="message"][data-align="end"]').getByRole("button",{name:"预览 首条.csv"})).toBeVisible();
  await page.getByRole("link",{name:"最近会话中新建会话"}).click();
  await expect(page).toHaveURL(origin+"/workspace");
  await expect(page.getByRole("heading",{name:"今天想研究什么？"})).toBeVisible();
  await page.locator('[data-slot="sidebar-content"]').getByRole("link",{name:"验收项目",exact:true}).click();
  await expect(page.getByRole("table",{name:"项目会话"}).getByRole("link",{name:"首条.csv"})).toBeVisible();
  await page.context().close();
}
