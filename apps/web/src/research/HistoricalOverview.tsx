import { useSearchParams } from "react-router";
import { useQuery } from "@tanstack/react-query";
import { lazy, Suspense, useState } from "react";
import { Button } from "../components/ui/button";
import { request } from "./workspace-request";
import type { Manifest } from "./PublishedResearchWorkspace";

const Chart=lazy(()=>import("./ReportChart"));
type Value=string|number|boolean|null;
type Row=Record<string,Value>;
const number=(value:Value|undefined)=>typeof value==="number" && Number.isFinite(value)?value:null;
const ratio=(value:Value|undefined)=>number(value)===null?"—":(value as number).toLocaleString("zh-CN",{style:"percent",minimumFractionDigits:2,maximumFractionDigits:2});
const money=(value:string|undefined)=>value===undefined?"—":Number(value).toLocaleString("zh-CN",{minimumFractionDigits:2,maximumFractionDigits:2});

function useRows(report:Manifest,table:string,columns:string[],horizon?:number) {
  return useQuery({queryKey:["report-chart",report.result_ref,table,columns,horizon],
    enabled:report.tables.some(t=>t.name===table) && (!["factor_daily_stats","factor_quantile_summary","factor_coverage"].includes(table) || horizon!==undefined),staleTime:Infinity,
    queryFn:async({signal})=>{
      const rows:Row[]=[];
      const params=new URLSearchParams({limit:"100"});
      for (const field of columns) params.append("select",field);
      if (horizon!==undefined) params.set("where",JSON.stringify({horizon_sessions:horizon}));
      let next:string|null;
      do {
        const page=await request<{rows:{values:Row}[];next_cursor:string|null}>("/api/results/"+encodeURIComponent(report.result_ref)+"/tables/"+table+"?"+params,signal);
        rows.push(...page.rows.map(r=>r.values));next=page.next_cursor;
        if(next)params.set("cursor",next);
      } while(next);
      return rows;
    }});
}

function Metrics({items}:{items:[string,string][]}) {
  return <dl className="console-metrics">{items.map(([label,value])=><div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>;
}

function Strategy({report}:{report:Manifest}) {
  const summary=useRows(report,"portfolio_summary",["metric_id","value"]);
  const curve=useRows(report,"portfolio_return_curve",["session","strategy_return","benchmark_return"]);
  const holdings=useRows(report,"terminal_holdings",["asset"]);
  const metrics=Object.fromEntries((summary.data??[]).map(r=>[r.metric_id,r.value]));
  const rows=curve.data??[];
  const valuation=report.closing_valuation;
  return <div className="console-report-stack">
    <Metrics items={[["策略累计收益",ratio(metrics.total_return)],["策略年化收益",ratio(metrics.net_cagr)],["沪深 300 累计收益",ratio(metrics.benchmark_return)],
      ["最大回撤",ratio(metrics.max_drawdown)],["平均单边换手率",ratio(metrics.turnover)]]}/>
    <section className="console-report-panel"><h2>累计收益</h2><Suspense fallback={<p>正在绘图…</p>}>
      <Chart title="策略与沪深 300 累计收益" percent labels={rows.map(r=>String(r.session))}
        series={[{name:"策略累计收益",values:rows.map(r=>number(r.strategy_return))},{name:"沪深 300",values:rows.map(r=>number(r.benchmark_return))}]}/></Suspense>
    </section>
    <section className="console-report-panel"><h2>期末账户</h2>
      {report.last_valued_at && <p>{report.last_valued_at.slice(0,10)} 收盘 · 人民币</p>}
      <Metrics items={[["净资产（元）",money(valuation?.net_asset_value)],["现金（元）",money(valuation?.cash)],["持仓市值（元）",money(valuation?.positions_value)],
        ...(report.account_snapshot?.as_of===report.last_valued_at ? [["持仓证券",holdings.data ? holdings.data.length+" 只" : "—"] as [string,string]] : [])]}/>
    </section>
    {[summary,curve,holdings].some(q=>q.isError) && <p role="alert">部分报告数据读取失败。<Button variant="ghost" onClick={()=>[summary,curve,holdings].filter(q=>q.isError).forEach(q=>void q.refetch())}>重试</Button></p>}
  </div>;
}

function Factor({report}:{report:Manifest}) {
  const summary=useRows(report,"factor_summary",["metric_id","horizon_sessions","value","valid_sessions"]);
  const horizons=[...new Set((summary.data??[]).map(r=>number(r.horizon_sessions)).filter((n):n is number=>n!==null))].sort((a,b)=>a-b);
  const [params]=useSearchParams();
  const initial=Number(params.get("horizon") ?? 5);
  const [chosen,setSelection]=useState<number|null>(null);
  const selection=chosen??(horizons.includes(initial)?initial:horizons[0]);
  const daily=useRows(report,"factor_daily_stats",["session","horizon_sessions","rank_ic"],selection);
  const groups=useRows(report,"factor_quantile_summary",["quantile","mean_return"],selection);
  const coverage=useRows(report,"factor_coverage",["horizon_sessions","paired"],selection);
  const rank=summary.data?.find(r=>r.metric_id==="mean_daily_rank_ic" && r.horizon_sessions===selection);
  return <div className="console-report-stack">
    <div className="flex items-center gap-2"><span>持有周期</span>{horizons.map(h=><Button key={h} variant={h===selection?"secondary":"ghost"} size="sm" aria-pressed={selection===h} onClick={()=>setSelection(h)}>{h} 日</Button>)}</div>
    <Metrics items={[["平均 Rank IC",number(rank?.value)?.toFixed(4)??"—"],["有效信号日",String(rank?.valid_sessions??"—")],
      ["配对样本（股 · 日）",number(coverage.data?.[0]?.paired)?.toLocaleString("zh-CN")??"—"],["持有周期",selection===undefined?"—":selection+" 日"]]}/>
    {report.tables.some(t=>t.name==="factor_daily_stats") && <section className="console-report-panel"><h2>每日 Rank IC</h2>
      <Suspense fallback={<p>正在绘图…</p>}><Chart title="每日 Rank IC" labels={(daily.data??[]).map(r=>String(r.session))}
        series={[{name:"Rank IC",values:(daily.data??[]).map(r=>number(r.rank_ic))}]}/></Suspense></section>}
    {report.tables.some(t=>t.name==="factor_quantile_summary") && <section className="console-report-panel"><h2>区间五分组平均远期收益</h2>
      <Suspense fallback={<p>正在绘图…</p>}><Chart title="区间五分组收益" bar percent labels={(groups.data??[]).map(r=>"Q"+r.quantile)}
        series={[{name:"平均远期收益",values:(groups.data??[]).map(r=>number(r.mean_return))}]}/></Suspense></section>}
    {summary.data && <section className="console-report-panel"><h2>各周期平均 Rank IC</h2><Metrics items={summary.data
      .filter(r=>r.metric_id==="mean_daily_rank_ic").map(r=>[r.horizon_sessions+" 日",number(r.value)?.toFixed(4)??"—"])}/></section>}
    {[summary,daily,groups,coverage].some(q=>q.isError) && <p role="alert">部分报告数据读取失败。<Button variant="ghost" onClick={()=>[summary,daily,groups,coverage].filter(q=>q.isError).forEach(q=>void q.refetch())}>重试</Button></p>}
  </div>;
}

export function HistoricalOverview({report}:{report:Manifest}) {
  return report.kind==="factor_evaluation"?<Factor report={report}/>:<Strategy report={report}/>;
}
