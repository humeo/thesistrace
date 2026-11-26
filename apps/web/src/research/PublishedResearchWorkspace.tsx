import {trackLink} from "./forward-directory";
import {ForwardTracking} from "./ForwardTracking";
import {ResearchBatchCard} from "./ResearchBatchCard";
import {PrepareFactorBacktest} from "./FactorBacktestActions";
import React from "react";
import { BrowserRouter, Link, Navigate, Routes, Route, useSearchParams } from "react-router";
import { Tabs, TabsList, TabsTrigger, TabsContent } from "../components/ui/tabs";
import { HistoricalSettings, ReportFields } from "./HistoricalSettings";
import { HistoricalOverview } from "./HistoricalOverview";
import { ConsoleLayout, ConsoleHistory } from "./ConsoleLayout";
import type { ConsoleIdentity } from "./ConsoleAccount";
import { useInfiniteQuery,useQuery } from "@tanstack/react-query";

import { Button } from "../components/ui/button";
import { CalendarDateField } from "../components/layout/CalendarDateField";
import { isIsoCalendarDate } from "../components/layout/calendarDate";
import { Input } from "../components/ui/input";
import { Alert, AlertDescription } from "../components/ui/alert";
import { formatTimestamp } from "../i18n/format";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "../components/ui/table";
import { request, RequestFailure } from "./workspace-request";
import { i18n, useTranslation } from "../i18n";
import { I18nextProvider } from "react-i18next";
import ProjectConversations from "./ProjectConversations";
import {useExperiment} from "./ExperimentSummary";
import ResearchRecords from "./ResearchRecords";
const DataPage=React.lazy(()=>import("./PublishedData").then(({PublishedData})=>({default:PublishedData})));
const OperatorData=React.lazy(()=>import("../operator/OperatorDataPage").then(({OperatorDataPage})=>({default:OperatorDataPage})));

function Failed({ error, retry }: { error: Error; retry: () => void }) {
  const {t}=useTranslation("projects");
  if (error instanceof RequestFailure && error.status === 401) {
    const params = new URLSearchParams(window.location.search);
    if (window.location.pathname === "/research") params.set("page","research");
    if (window.location.pathname === "/workspace") params.set("page","workspace");
    if (window.location.pathname === "/daily-tracks") params.set("page","daily-tracks");
    if (window.location.pathname === "/data") params.set("page","data");
    if (window.location.pathname === "/operator/data") params.set("page","operator-data");
    return <a href={"/auth/login" + (params.size ? "?" + params : "")}>{t("login")}</a>;
  }
  if (error instanceof RequestFailure && [403, 404].includes(error.status)) {
    return <p role="status">{t("inaccessible")}</p>;
  }
  return <Alert variant="destructive"><AlertDescription>{t("recordError")} <Button variant="outline" onClick={retry}>{t("retry")}</Button></AlertDescription></Alert>;
}

type TableInfo={name:string;kind:string;window:{from:string;to:string};evidence_ref:string|null;expires_at:string|null;columns:{name:string;filter_ops:string[]}[]};
export type Manifest = {
  coverage: {window:{from:string;to:string};eligible:number|null;paired:number|null;valid_sessions:number|null};
  metrics: {key:{id:string;version:string};minimum_pairs:number|null}[];
  closing_valuation?:{net_asset_value:string;cash:string;positions_value:string};
  last_valued_at?:string;
  account_snapshot?:{as_of:string;cash:string;currency:string;account_ref:string};
  benchmark_baseline?:{as_of:string|null;id:string}|null;
  plan_ref:string;
  kind: "factor_evaluation" | "strategy_backtest";
  result_ref: string;
  owner: { experiment_id?: string; forward_test_id?: string };
  data_ref: string;
  published_at: string;
  tables: TableInfo[];
};
type Page = { columns: { name: string }[]; rows: { values: Record<string, unknown> }[];next_cursor:string|null;
  availability?:"available"|"expired"|"not_recorded" };

function ResultTable({resultRef,info}:{resultRef:string;info:TableInfo}) {
  const {t}=useTranslation("projects");
  const table=info.name;
  const [draft,setDraft]=React.useState({session:"",asset:""});
  const [invalidDate,setInvalidDate]=React.useState(false);
  const [applied,setApplied]=React.useState<Record<string,string>>({});
  const canFilter=(field:string)=>info.columns.some(c=>c.name===field && c.filter_ops.includes("eq"));
  const params=new URLSearchParams(window.location.search);
  const where=new URLSearchParams();
  const horizon=Number(params.get("horizon"));
  if(Object.keys(applied).length)where.set("where",JSON.stringify(applied));
  if(table==="factor_summary" && params.get("metric")==="mean_daily_rank_ic" && Number.isSafeInteger(horizon) && horizon>0){
    where.set("where",JSON.stringify({metric_id:"mean_daily_rank_ic",horizon_sessions:horizon}));
  }
  const page = useInfiniteQuery({
    queryKey: ["result",resultRef,table,where.toString()],initialPageParam:null as string|null,
    queryFn: ({signal,pageParam})=>{
      const query=new URLSearchParams(where);
      if(pageParam)query.set("cursor",pageParam);
      const path=info.evidence_ref?"/api/evidence/"+encodeURIComponent(info.evidence_ref):
        "/api/results/"+encodeURIComponent(resultRef)+"/tables/"+encodeURIComponent(table);
      return request<Page>(path+"?"+query,signal);
    },getNextPageParam:p=>p.next_cursor,
  });
  const refresh=page.refetch;
  React.useEffect(()=>{
    if(!info.expires_at)return;
    const delay=Date.parse(info.expires_at)-Date.now();
    if(delay<=0)return;
    const timer=window.setTimeout(()=>void refresh(),delay);
    return ()=>window.clearTimeout(timer);
  },[info.expires_at,refresh]);
  if (page.isPending) return <p role="status">正在读取结果…</p>;
  if (page.isError) return <Failed error={page.error} retry={() => void page.refetch()} />;
  const columns=page.data.pages[0].columns;
  const available=page.data.pages[0].availability;
  if(available==="expired" || available==="not_recorded")return <p role="status">{available==="expired"?"执行事件已到期。发布后固定保留 7 天。":"这份报告没有采集执行事件。"}</p>;
  return <>{info.expires_at && <p>发布后保留 7 天，截止于 {formatTimestamp(info.expires_at)} UTC。</p>}
    {(canFilter("asset") || canFilter("session")) && <form className="flex gap-3" onSubmit={e=>{
      e.preventDefault();
      if(draft.session && (!isIsoCalendarDate(draft.session) || draft.session<info.window.from || draft.session>info.window.to)){
        setInvalidDate(true);
        return;
      }
      setApplied(Object.fromEntries(Object.entries(draft).filter(([,v])=>v)));
    }}>
      {canFilter("session") && <CalendarDateField id="report-trading-date" label={t("sessionFilter")}
        openLabel={t("openReportCalendar")} value={draft.session} minimum={info.window.from} maximum={info.window.to}
        errorId="report-trading-date-error" error={invalidDate?t("invalidReportDate"):undefined}
        onChange={session=>{setInvalidDate(false);setDraft({...draft,session});}}/>}
      {canFilter("asset") && <label>{t("assetFilter")}<Input value={draft.asset} onChange={e=>setDraft({...draft,asset:e.target.value})}/></label>}
      <Button type="submit" variant="outline" className="self-end">{t("filterTable")}</Button>
    </form>}
    <Table scrollLabel={table}>
    <TableHeader><TableRow>{columns.map(col => <TableHead key={col.name}>{columnLabels[col.name] ?? col.name}</TableHead>)}</TableRow></TableHeader>
    <TableBody>{page.data.pages.flatMap(p=>p.rows).map((row, index) => <TableRow key={index}>
      {columns.map(col => <TableCell key={col.name}>{formatCell(col.name,row.values[col.name])}</TableCell>)}
    </TableRow>)}</TableBody>
  </Table>{!page.data.pages.some(p=>p.rows.length) && <p role="status">当前条件下没有记录。</p>}{page.hasNextPage && <Button variant="outline" disabled={page.isFetchingNextPage} onClick={()=>void page.fetchNextPage()}>{t("moreRecords")}</Button>}</>;
}

const tableLabels:Record<string,string> = {
  terminal_holdings:"期末持仓",execution_events:"执行事件",factor_coverage:"样本覆盖",factor_quantile_summary:"五分组收益",
};
const eventLabels:Record<string,string>={filled:"已成交",partial_fill:"部分成交",pending_at_cutoff:"截止时待执行",
  rejected:"已拒绝",cancelled:"已取消",unfilled:"未成交",skipped:"已跳过"};
function formatCell(name:string,value:unknown) {
  if(value==null)return "—";
  if(name==="mean_return" && typeof value==="number")return value.toLocaleString("zh-CN",{style:"percent",minimumFractionDigits:2,maximumFractionDigits:2});
  if(name==="quantile")return "Q"+value;
  if(name==="horizon_sessions")return value+" 日";
  if(name==="event_kind")return eventLabels[String(value)]??String(value);
  if(typeof value==="number")return value.toLocaleString("zh-CN",{maximumFractionDigits:6});
  return String(value);
}
const columnLabels:Record<string,string> = {
  horizon_sessions:"持有周期",eligible:"入池",scored:"已评分",labeled:"有远期收益",paired:"成功配对",quantile:"分组",mean_return:"平均收益",valid_sessions:"有效交易日",
  asset:"证券",shares:"持仓股数",sellable_shares:"可卖股数",as_of:"时点",close_value:"收盘市值",
  event_id:"事件编号",decision_id:"决策编号",order_id:"委托编号",session:"交易日",event_kind:"事件类型",target_shares:"目标股数",filled_shares:"成交股数",reason:"原因",
};

function RecordTitle({name,kind,state,period,created}:{name:string;kind:Manifest["kind"];state:string;period:{from:string;to:string};created?:string}) {
  return <header className="console-report-title"><Link to="/research">‹ 研究记录</Link>
    <p>{kind==="strategy_backtest"?"策略回测":"因子评估"} · {state}</p><h1>{name}</h1>
    <p>决策区间 {period.from} 至 {period.to}{created && " · 创建于 "+formatTimestamp(created,{timeZone:"Asia/Shanghai",dateStyle:"medium"})}</p></header>;
}

function HistoricalReport({report}:{report:Manifest}) {
  const id=report.owner.experiment_id!;
  const experiment=useExperiment(id);
  const record=experiment.data;
  const [params]=useSearchParams();
  const [selected,setSelected]=React.useState("");
  const tables=report.tables.filter(t=>Object.hasOwn(tableLabels,t.name));
  const table=tables.find(t=>t.name===selected) ?? tables[0];
  return <section className="console-report-stack">
    <RecordTitle name={record?.name || "研究报告"} kind={report.kind} state="已完成" created={record?.created_at}
      period={record?{from:record.run.period.decision_from,to:record.run.period.decision_to}:report.coverage.window}/>
    <Tabs defaultValue={params.get("tab")==="settings"?"settings":"overview"}><TabsList aria-label="研究报告">
      <TabsTrigger value="overview">结果概览</TabsTrigger><TabsTrigger value="settings">研究设置</TabsTrigger><TabsTrigger value="data">数据明细</TabsTrigger>
    </TabsList>
    <TabsContent value="overview"><HistoricalOverview report={report}/></TabsContent>
    <TabsContent value="settings"><div className="console-report-stack">
      {record?<HistoricalSettings data={record} report={report}/>:experiment.isError?
        <Failed error={experiment.error} retry={()=>void experiment.refetch()}/>:<p role="status">正在读取研究设置…</p>}
      <ReportFields title="报告信息" fields={[["报告版本",report.result_ref],["数据版本",report.data_ref],
        ["方案版本",report.plan_ref],["发布时间",formatTimestamp(report.published_at)+" UTC"]]}/>
    </div></TabsContent>
    <TabsContent value="data"><section className="console-report-stack">{table ? <>
      <div className="flex gap-2">{tables.map(t=><Button variant={t.name===table.name?"secondary":"ghost"} size="sm" key={t.name}
        onClick={()=>setSelected(t.name)}>{tableLabels[t.name]}</Button>)}</div>
      {table.name==="terminal_holdings" && report.account_snapshot && <ReportFields title="结算账户" fields={[
        ["结算时点",report.account_snapshot.as_of],["现金余额",report.account_snapshot.cash+" "+report.account_snapshot.currency],["账户引用",report.account_snapshot.account_ref]]}/>}
      <ResultTable key={table.name} resultRef={report.result_ref} info={table}/>
    </>:<p>此报告没有发布明细表。</p>}</section></TabsContent></Tabs>
    <div className="flex items-center gap-4"><Link to={"/workspace?"+new URLSearchParams({attach:report.result_ref})}>在工作区讨论</Link>
      {report.kind==="factor_evaluation" && <PrepareFactorBacktest resultRef={report.result_ref}/>}</div>
  </section>;
}

function Report({ resultRef }: { resultRef: string }) {
  const report = useQuery({
    queryKey: ["result", resultRef],
    queryFn: ({ signal }) => request<Manifest>("/api/results/" + encodeURIComponent(resultRef), signal),
  });
  if (report.isPending) return <p role="status">正在打开报告…</p>;
  if (report.isError) return <Failed error={report.error} retry={() => void report.refetch()} />;
  if (report.data.owner.experiment_id) return <HistoricalReport report={report.data}/>;
  const track=report.data.owner.forward_test_id;
  return track?<Navigate replace to={trackLink(track,resultRef)}/>:<p role="alert">无法识别报告所属的研究。</p>;
}

function ExperimentDetails({id}:{id:string}) {
  const {t}=useTranslation("projects");
  const detail=useExperiment(id);
  if (detail.isPending) return <p role="status">{t("loading")}</p>;
  if (detail.isError) return <Failed error={detail.error} retry={()=>void detail.refetch()} />;
  const data=detail.data;
  if(data.result_ref)return <Navigate replace to={"/research?"+new URLSearchParams({report:data.result_ref})}/>;
  const {progress,error}=data;
  return <section className="console-report-stack">
    <RecordTitle name={data.name} kind={data.kind} state={t(`experimentState.${data.state}`)} created={data.created_at}
      period={{from:data.run.period.decision_from,to:data.run.period.decision_to}}/>
    <Tabs defaultValue="progress"><TabsList aria-label="研究详情"><TabsTrigger value="progress">执行进度</TabsTrigger>
      <TabsTrigger value="settings">研究设置</TabsTrigger></TabsList><TabsContent value="progress">
      <section className="console-report-panel"><h2>{t(`experimentState.${data.state}`)}</h2>
        <p role="status">已处理 {progress.completed}{progress.total==null?"":" / "+progress.total} 个交易日</p>
        {progress.total!=null && progress.total>0 && <progress aria-label="交易日进度" value={progress.completed} max={progress.total}/>}
        {error && <Alert variant="destructive"><AlertDescription><p>{error.message}</p><ul>{error.issues?.map((issue,i)=>
          <li key={i}>{issue.message} <code>{issue.code}</code></li>)}</ul></AlertDescription></Alert>}
      </section></TabsContent><TabsContent value="settings"><HistoricalSettings data={data}/></TabsContent></Tabs></section>;
}

function ResearchRoute() {
  const [params] = useSearchParams();
  const report = params.get("report"), batch = params.get("batch"), experiment = params.get("experiment");
  return <div className="console-page">{report ? <Report key={report} resultRef={report} /> :
    batch ? <ResearchBatchCard key={batch} id={batch} /> : experiment ? <ExperimentDetails key={experiment} id={experiment} /> : <ResearchRecords />}</div>;
}

function WorkspaceRoute() {
  const [params] = useSearchParams();
  return params.get("view") === "history" ? <ConsoleHistory /> : <ProjectConversations />;
}

const consoleLanguage = i18n.cloneInstance({ lng: "zh-CN" });

export default function Workspace() {
  const account = useQuery({ queryKey: ["workspace-account"], queryFn: ({ signal }) => request<ConsoleIdentity>("/api/workspace/account", signal) });
  if (account.isPending) return <main className="p-8" role="status">正在打开工作区…</main>;
  if (account.isError) return <main className="p-8"><Failed error={account.error} retry={() => void account.refetch()} /></main>;
  return <BrowserRouter><React.Suspense fallback={<p role="status">正在读取…</p>}><Routes>
    <Route path="/operator/data" element={<main className="mx-auto max-w-5xl p-8"><OperatorData /></main>} />
    <Route element={<I18nextProvider i18n={consoleLanguage}><ConsoleLayout account={account.data} /></I18nextProvider>}>
      <Route path="/workspace" element={<WorkspaceRoute />} />
      <Route path="/research" element={<ResearchRoute />} />
      <Route path="/daily-tracks" element={<div className="console-page"><ForwardTracking /></div>} />
      <Route path="/data" element={<div className="console-page"><DataPage /></div>} />
      <Route path="*" element={<p className="console-page">找不到这个页面。</p>} />
    </Route>
  </Routes></React.Suspense></BrowserRouter>;
}
