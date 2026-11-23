import {ForwardTracking} from "./ForwardTracking";
import {ResearchBatchCard} from "./ResearchBatchCard";
import {PrepareFactorBacktest} from "./FactorBacktestActions";
import React from "react";
import { useInfiniteQuery,useQuery } from "@tanstack/react-query";

import { Button } from "../components/ui/button";
import { CalendarDateField } from "../components/layout/CalendarDateField";
import { isIsoCalendarDate } from "../components/layout/calendarDate";
import { Input } from "../components/ui/input";
import { Alert, AlertDescription } from "../components/ui/alert";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "../components/ui/select";
import { formatTimestamp } from "../i18n/format";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "../components/ui/table";
import { request, RequestFailure } from "./workspace-request";
import { useTranslation } from "../i18n";
import ProjectConversations from "./ProjectConversations";
import {ExperimentSummary,useExperiment} from "./ExperimentSummary";
import ResearchRecords from "./ResearchRecords";
const DataPage=React.lazy(()=>import("./PublishedData").then(({PublishedData})=>({default:PublishedData})));
const OperatorData=React.lazy(()=>import("../operator/OperatorDataPage").then(({OperatorDataPage})=>({default:OperatorDataPage})));

function Failed({ error, retry }: { error: Error; retry: () => void }) {
  const {t}=useTranslation("projects");
  if (error instanceof RequestFailure && error.status === 401) {
    const params = new URLSearchParams(window.location.search);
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
type Manifest = {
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
  const available=page.data.pages.at(-1)?.availability;
  if(available==="expired" || available==="not_recorded")return <p role="status">{t(available==="expired"?"sampleExpired":"samplesAbsent")}</p>;
  return <>{info.expires_at && <p>{t("expires")} {formatTimestamp(info.expires_at)}</p>}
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
    <TableHeader><TableRow>{columns.map(col => <TableHead key={col.name}>{col.name}</TableHead>)}</TableRow></TableHeader>
    <TableBody>{page.data.pages.flatMap(p=>p.rows).map((row, index) => <TableRow key={index}>
      {columns.map(col => <TableCell key={col.name}>{row.values[col.name] == null ? "—" : String(row.values[col.name])}</TableCell>)}
    </TableRow>)}</TableBody>
  </Table>{page.hasNextPage && <Button variant="outline" disabled={page.isFetchingNextPage} onClick={()=>void page.fetchNextPage()}>{t("moreRecords")}</Button>}</>;
}

function Report({ resultRef }: { resultRef: string }) {
  const { t } = useTranslation("projects");
  const [selected, setSelected] = React.useState("");
  const report = useQuery({
    queryKey: ["result", resultRef],
    queryFn: ({ signal }) => request<Manifest>("/api/results/" + encodeURIComponent(resultRef), signal),
  });
  if (report.isPending) return <p role="status">正在打开报告…</p>;
  if (report.isError) return <Failed error={report.error} retry={() => void report.refetch()} />;
  const tables = report.data.tables;
  const table = tables.find(t=>t.name===selected)??tables[0];
  return <section className="space-y-4">
    {report.data.owner.forward_test_id?<a href={"/daily-tracks?"+new URLSearchParams({track:report.data.owner.forward_test_id})}>{t("tracking")}</a>:<a href="/research">返回研究记录</a>}
    {report.data.owner.experiment_id && <a className="ml-4" href={"/workspace?" + new URLSearchParams({attach:resultRef})}>{t("referenceAction")}</a>}
    <h1 className="text-xl">研究报告</h1>
    {report.data.kind==="factor_evaluation" && report.data.owner.experiment_id && <PrepareFactorBacktest key={resultRef} resultRef={resultRef}/>}
    <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
      <dt>编号</dt><dd>{report.data.owner.experiment_id ? <a href={"/research?"+new URLSearchParams({experiment:report.data.owner.experiment_id})}>{report.data.owner.experiment_id}</a> : report.data.owner.forward_test_id}</dd>
      <dt>版本</dt><dd>{resultRef}</dd><dt>数据快照</dt><dd>{report.data.data_ref}</dd>
      <dt>发布时间</dt><dd>{formatTimestamp(report.data.published_at)}</dd>
    </dl>
    {table && <><Select value={table.name} onValueChange={value => { if (value) setSelected(value); }}>
      <SelectTrigger aria-label="结果表"><SelectValue /></SelectTrigger>
      <SelectContent>{tables.map(t => <SelectItem key={t.name} value={t.name}>{t.name}</SelectItem>)}</SelectContent>
    </Select><ResultTable key={table.name} resultRef={resultRef} info={table} /></>}
  </section>;
}

function ExperimentDetails({id}:{id:string}) {
  const {t}=useTranslation("projects");
  const detail=useExperiment(id);
  if (detail.isPending) return <p role="status">{t("loading")}</p>;
  if (detail.isError) return <Failed error={detail.error} retry={()=>void detail.refetch()} />;
  const data=detail.data;
  return <section className="space-y-3"><h1>{data.name}</h1><code>{data.experiment_id}</code>
    <p role="status">{t(`experimentState.${data.state}`)}</p><ExperimentSummary data={data}/>
    {data.result_ref && <a href={"/research?"+new URLSearchParams({report:data.result_ref})}>{t("openReport")} {data.result_ref}</a>}</section>;
}

export default function Workspace() {
  const { t } = useTranslation("projects");
  const account = useQuery({ queryKey: ["account"], queryFn: ({ signal }) => request("/api/researcher/bootstrap", signal, "POST") });
  const report = new URLSearchParams(window.location.search).get("report");
  const batch = new URLSearchParams(window.location.search).get("batch");
  const experiment = new URLSearchParams(window.location.search).get("experiment");
  return <main className="mx-auto max-w-5xl space-y-6 p-8">
    {account.isPending ? <p role="status">正在打开工作区…</p> : account.isError ?
      <Failed error={account.error} retry={() => void account.refetch()} /> :
      <><header className="flex items-center justify-between"><strong>QAgentis</strong>
        <nav className="flex gap-4 text-sm"><a href="/workspace">{t("space")}</a><a href="/research">{t("records")}</a><a href="/daily-tracks">{t("tracking")}</a><a href="/data">{t("data")}</a></nav>
        <form action="/auth/logout" method="post"><Button type="submit" variant="ghost">退出登录</Button></form></header>
      {window.location.pathname === "/operator/data" ? <React.Suspense fallback={<p role="status">{t("loading")}</p>}><OperatorData/></React.Suspense> :
      window.location.pathname === "/daily-tracks" ? <ForwardTracking/> : window.location.pathname === "/workspace" ? <ProjectConversations /> : window.location.pathname === "/data" ?
        <React.Suspense fallback={<p role="status">{t("loading")}</p>}><DataPage/></React.Suspense> : report ? <Report resultRef={report} /> :
        batch ? <ResearchBatchCard id={batch}/> : experiment ? <ExperimentDetails id={experiment} /> : <ResearchRecords />}</>}
  </main>;
}
