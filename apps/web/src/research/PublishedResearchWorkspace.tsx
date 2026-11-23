import React from "react";
import { useQuery } from "@tanstack/react-query";

import { Button } from "../components/ui/button";
import { Alert, AlertDescription } from "../components/ui/alert";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "../components/ui/select";
import { formatTimestamp } from "../i18n/format";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "../components/ui/table";
import { request, RequestFailure } from "./workspace-request";
import { useTranslation } from "../i18n";
import ProjectConversations from "./ProjectConversations";
import {ExperimentSummary,useExperiment} from "./ExperimentSummary";
const DataPage=React.lazy(()=>import("./PublishedData").then(({PublishedData})=>({default:PublishedData})));
const OperatorData=React.lazy(()=>import("../operator/OperatorDataPage").then(({OperatorDataPage})=>({default:OperatorDataPage})));

function Failed({ error, retry }: { error: Error; retry: () => void }) {
  const {t}=useTranslation("projects");
  if (error instanceof RequestFailure && error.status === 401) {
    const params = new URLSearchParams(window.location.search);
    if (window.location.pathname === "/workspace") params.set("page","workspace");
    if (window.location.pathname === "/data") params.set("page","data");
    if (window.location.pathname === "/operator/data") params.set("page","operator-data");
    return <a href={"/auth/login" + (params.size ? "?" + params : "")}>{t("login")}</a>;
  }
  if (error instanceof RequestFailure && [403, 404].includes(error.status)) {
    return <p role="status">{t("inaccessible")}</p>;
  }
  return <Alert variant="destructive"><AlertDescription>{t("recordError")} <Button variant="outline" onClick={retry}>{t("retry")}</Button></AlertDescription></Alert>;
}

type Manifest = {
  result_ref: string;
  owner: { experiment_id?: string; forward_test_id?: string };
  data_ref: string;
  published_at: string;
  tables: { name: string; kind: string }[];
};
type Page = { columns: { name: string }[]; rows: { values: Record<string, unknown> }[] };

function ResultTable({ resultRef, table }: { resultRef: string; table: string }) {
  const page = useQuery({
    queryKey: ["result", resultRef, table],
    queryFn: ({ signal }) => request<Page>("/api/results/" + encodeURIComponent(resultRef) + "/tables/" + encodeURIComponent(table), signal),
  });
  if (page.isPending) return <p role="status">正在读取结果…</p>;
  if (page.isError) return <Failed error={page.error} retry={() => void page.refetch()} />;
  return <Table scrollLabel={table}>
    <TableHeader><TableRow>{page.data.columns.map(col => <TableHead key={col.name}>{col.name}</TableHead>)}</TableRow></TableHeader>
    <TableBody>{page.data.rows.map((row, index) => <TableRow key={index}>
      {page.data.columns.map(col => <TableCell key={col.name}>{row.values[col.name] == null ? "—" : String(row.values[col.name])}</TableCell>)}
    </TableRow>)}</TableBody>
  </Table>;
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
  const tables = report.data.tables.filter(t => t.kind === "result");
  const table = selected || tables[0]?.name;
  return <section className="space-y-4">
    <a href="/research">返回研究记录</a>
    {report.data.owner.experiment_id && <a className="ml-4" href={"/workspace?" + new URLSearchParams({attach:resultRef})}>{t("referenceAction")}</a>}
    <h1 className="text-xl">研究报告</h1>
    <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
      <dt>编号</dt><dd>{report.data.owner.experiment_id ?? report.data.owner.forward_test_id}</dd>
      <dt>版本</dt><dd>{resultRef}</dd><dt>数据快照</dt><dd>{report.data.data_ref}</dd>
      <dt>发布时间</dt><dd>{formatTimestamp(report.data.published_at)}</dd>
    </dl>
    {table && <><Select value={table} onValueChange={value => { if (value) setSelected(value); }}>
      <SelectTrigger aria-label="结果表"><SelectValue /></SelectTrigger>
      <SelectContent>{tables.map(t => <SelectItem key={t.name} value={t.name}>{t.name}</SelectItem>)}</SelectContent>
    </Select><ResultTable resultRef={resultRef} table={table} /></>}
  </section>;
}

type Experiment = { experiment_id: string; name: string; result_ref: string | null };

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

function Records() {
  const records = useQuery({ queryKey: ["experiments"],
    queryFn: ({ signal }) => request<{items: Experiment[]}>("/api/experiments", signal) });
  if (records.isPending) return <p role="status">正在读取研究记录…</p>;
  if (records.isError) return <Failed error={records.error} retry={() => void records.refetch()} />;
  return <section><h1 className="text-xl">研究记录</h1>
    {records.data.items.length ? <ul>{records.data.items.map(row => <li key={row.experiment_id}>
      {row.result_ref ? <a href={"/research?report=" + encodeURIComponent(row.result_ref)}>{row.name || row.experiment_id}</a> : row.name}
    </li>)}</ul> : <p>还没有已发布的报告。</p>}
  </section>;
}

export default function Workspace() {
  const { t } = useTranslation("projects");
  const account = useQuery({ queryKey: ["account"], queryFn: ({ signal }) => request("/api/researcher/bootstrap", signal, "POST") });
  const report = new URLSearchParams(window.location.search).get("report");
  const experiment = new URLSearchParams(window.location.search).get("experiment");
  return <main className="mx-auto max-w-5xl space-y-6 p-8">
    {account.isPending ? <p role="status">正在打开工作区…</p> : account.isError ?
      <Failed error={account.error} retry={() => void account.refetch()} /> :
      <><header className="flex items-center justify-between"><strong>QAgentis</strong>
        <nav className="flex gap-4 text-sm"><a href="/workspace">{t("space")}</a><a href="/research">{t("records")}</a><a href="/data">{t("data")}</a></nav>
        <form action="/auth/logout" method="post"><Button type="submit" variant="ghost">退出登录</Button></form></header>
      {window.location.pathname === "/operator/data" ? <React.Suspense fallback={<p role="status">{t("loading")}</p>}><OperatorData/></React.Suspense> :
      window.location.pathname === "/workspace" ? <ProjectConversations /> : window.location.pathname === "/data" ?
        <React.Suspense fallback={<p role="status">{t("loading")}</p>}><DataPage/></React.Suspense> : report ? <Report resultRef={report} /> :
        experiment ? <ExperimentDetails id={experiment} /> : <Records />}</>}
  </main>;
}
