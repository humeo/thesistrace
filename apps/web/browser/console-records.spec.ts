import { expect, test } from "./workbench-fixture";

test("研究记录按筛选结果跳页，更改搜索后回到第一页", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1717, height: 916 });
  const projects = [{id: "project-1", title: "技术选型"}, {id: "project-2", title: "写作资料"}];
  const folders = [{folder_id: "folder_default",name:"默认",kind:"default"}, {folder_id:"momentum",name:"动量研究",kind:"regular"}];
  const names = ["20 日动量的五日预测力","低波动前二十等权组合","行业中性后的反转信号","成交额过滤的敏感性","价值与质量双因子组合","短期反转的持有期比较","周频再平衡与交易成本","换手率与未来收益","动量因子的行业暴露","低波动组合的回撤控制"];
  const visits: {page: number; q: string}[] = [];
  await page.route("**/api/**", async route => {
    const {pathname,searchParams} = new URL(route.request().url());
    if(pathname === "/api/workspace/projects") return route.fulfill({json:{items:projects}});
    if(pathname === "/api/workspace/conversations") return route.fulfill({json:{items:[]}});
    if(pathname === "/api/workspace/account") return route.fulfill({json:{name:"林舟",email:"lin@example.test",plan:"free",researcher_id:"u1"}});
    if(pathname === "/api/research-folders") return route.fulfill({json:{items:folders,next_cursor:null}});
    if(pathname !== "/api/workspace/records") throw Error("Unexpected request "+pathname);
    const q = JSON.parse(searchParams.get("filters")!).q ?? "";
    const current=Number(searchParams.get("page"));
    visits.push({page:current,q});
    const items = names.filter(name=>name.includes(q)).map((name,i)=>({
      experiment_id: "e"+i, name, folder_id: "momentum", state:"succeeded", created_at:"2026-11-25T12:00:00Z",
      period:{decision_from:"2025-01-02",decision_to:"2026-10-30"},kind:i%2?"strategy_backtest":"factor_evaluation",
      result_ref:"r"+i, metrics:[{value:i%2?0.0664:0.064,key:{id:i%2?"total_return":"mean_daily_rank_ic",horizon_sessions:5}}]
    }));
    const total=q?items.length:128;
    return route.fulfill({json:{items: current === 13 ? items.slice(0,8) : items,total,snapshot:"s1"}});
  });
  await page.goto("/research");
  await expect(page.getByRole("row")).toHaveCount(11);
  await expect(page.getByRole("button",{name:"新建文件夹"})).toBeVisible();
  await expect(page.getByRole("cell",{name:"Rank IC +0.064",exact:true}).first()).toBeVisible();
  const search=page.getByPlaceholder("搜索研究名称、备注或表达式");
  const controls=[search,page.getByRole("combobox",{name:"研究类型"}),page.getByRole("button",{name:"文件夹",exact:true}),page.getByRole("combobox",{name:"记录排序"})];
  const centers=await Promise.all(controls.map(async control=>{const box=await control.boundingBox();return box!.y+box!.height/2;}));
  expect(Math.max(...centers)-Math.min(...centers)).toBeLessThan(3);
  await page.screenshot({path:testInfo.outputPath("records.png")});
  const pages=page.getByRole("navigation",{name:"研究记录分页"});
  await pages.getByRole("button",{name:"第 13 页",exact:true}).click();
  await expect(pages).toContainText("第 121–128 条");
  await search.fill("动量");
  await expect(page.getByRole("row")).toHaveCount(3);
  await expect(pages).toContainText("第 1–2 条");
  expect(visits.at(-1)).toEqual({page:1,q:"动量"});
});
