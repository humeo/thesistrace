import React from "react";
import { Bubble, Sender } from "@ant-design/x";
const AssistantMarkdown = React.lazy(() => import("../chat/AssistantMarkdown").then(({AssistantMarkdown})=>({default:AssistantMarkdown})));
const ResearchActivity = React.lazy(() => import("../chat/researchA2UI").then(({ResearchA2UIActivity})=>({default:ResearchA2UIActivity})));
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "../i18n";
import { Button } from "../components/ui/button";
import { Input } from "../components/ui/input";
import { ChatUiProvider } from "../chat/ChatUiProvider";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "../components/ui/select";
import { request } from "./workspace-request";
import {PrepareFactorBacktest} from "./FactorBacktestActions";
import {UserQuestionCard,type UserQuestion} from "./UserQuestionCard";

type Named = {id:string;title:string};
type Reference = {experiment_id:string;result_ref:string};
type Project = Named & {conversations:{id:string;title:string|null}[];reports:{experiment_id:string;result_ref:string|null}[]};
type Message = {id:number;kind:"user" | "assistant";text:string;failure?:string} | ({id:number;kind:"report";research_kind:string} & Reference) | UserQuestion |
  ({id:number;kind:"factor-backtest";signal_ref:string;run:{data_ref:string;period:{decision_from:string;decision_to:string}}} & Reference) |
  {id:number;kind:"batch";batch_id:string;surface:Record<string,unknown>;starts_turn?:boolean} |
  {id:number;kind:"experiment";research_kind?:string;experiment_id:string;result_ref:string|null;surface:Record<string,unknown>;starts_turn?:true};
type Queued = {id:number;kind:"user";text:string} | Extract<Message,{kind:"experiment"|"batch"}>;
type History = {messages:Message[];before:number | null;running:boolean;partial:string;queued:Queued[];awaiting_completion:boolean};
const projects = "/api/workspace/projects";
const reportLink = (ref:string) => "/research?" + new URLSearchParams({report:ref});
function locationFor(project?:string,chat?:string,ref?:string) {
  const search = new URLSearchParams();
  if (project) search.set("project",project);
  if (chat) search.set("chat",chat);
  if (ref) search.set("attach",ref);
  return "/workspace" + (search.size ? "?" + search : "");
}
function Notice({retry}:{retry?:()=>void}) {
  const {t} = useTranslation("projects");
  return <p role="alert" className="text-sm text-destructive">{t("error")} {retry && <Button size="sm" variant="ghost" onClick={retry}>{t("retry")}</Button>}</p>;
}

const linksOnly=new Set<string>();
function ExperimentActivity({item,details}:{item:Extract<Message,{kind:"experiment"|"batch"}>;details:ReadonlySet<string>}) {
  const {t}=useTranslation("projects");
  return <React.Suspense fallback={<p role="status">{t("loading")}</p>}>
    <ResearchActivity key={item.kind==="batch"?item.batch_id:item.result_ref ?? "receipt"} detailIds={details}
      message={{role:"activity",activityType:"a2ui-surface",id:"a2ui-surface-"+item.id,content:item.surface}} />
  </React.Suspense>;
}

function Thread({url,initialRef,projectKey}:{url:string;initialRef:string;projectKey:string}) {
  const {t} = useTranslation("projects");
  const cache = useQueryClient();
  const [draft,setDraft] = React.useState("");
  const [ref,setRef] = React.useState(initialRef);
  const submitted = React.useRef<{text:string;request_id:string} | null>(null);
  const history = useInfiniteQuery({
    queryKey:["conversation",url],initialPageParam:null as number | null,
    queryFn:({pageParam,signal}) => request<History>(url + (pageParam ? "?before=" + pageParam : ""),signal),
    getNextPageParam:page => page.before ?? undefined,
    refetchInterval:query => {
      const state=query.state.data?.pages[0];
      return state?.running ? 600 : state?.awaiting_completion ? 2000 : false;
    },
  });
  const refresh = () => cache.invalidateQueries({queryKey:["conversation",url]});
  const send = useMutation({
    mutationFn:async (text:string) => {
      if (submitted.current?.text !== text) submitted.current = {text,request_id:crypto.randomUUID()};
      return request(url + "/messages",undefined,"POST",submitted.current);
    },
    onSuccess:async () => {submitted.current = null;setDraft("");await Promise.all([refresh(),cache.invalidateQueries({queryKey:["project",projectKey]})]);},
  });
  const records=useInfiniteQuery({queryKey:["report-references"],initialPageParam:null as string|null,
    queryFn:({signal,pageParam})=>request<{items:(Reference & {name:string})[];next_cursor:string|null}>(
      "/api/workspace/report-references"+(pageParam?"?"+new URLSearchParams({cursor:pageParam}):""),signal),
    getNextPageParam:page=>page.next_cursor});
  const attach = useMutation({
    mutationFn:() => request(url + "/reports",undefined,"POST",{result_ref:ref}),
    onSuccess:async () => {setRef("");await Promise.all([refresh(),cache.invalidateQueries({queryKey:["project",projectKey]})]);},
  });
  const latest = history.data?.pages[0];
  const items = history.data?.pages.slice().reverse().flatMap(page => page.messages) ?? [];
  const turnStart=items.map(item=>item.kind==="user" || ((item.kind==="experiment" || item.kind==="batch") && !!item.starts_turn)).lastIndexOf(true);
  const latestRefs=[...items.slice(Math.max(0,turnStart)),...(latest?.queued ?? [])]
    .flatMap(item=>item.kind==="batch"?[item.batch_id]:item.kind==="experiment"?[item.experiment_id]:[]).reverse();
  const details=new Set([...new Set(latestRefs)].slice(0,5));
  return <ChatUiProvider><div className="mx-auto flex min-h-[30rem] max-w-[808px] flex-col gap-5">
    {history.isError && <Notice retry={() => void history.refetch()} />}
    {history.isPending && <p role="status">{t("loading")}</p>}
    {history.hasNextPage && <Button variant="ghost" size="sm" disabled={history.isFetchingNextPage} onClick={() => void history.fetchNextPage()}>{t("older")}</Button>}
    <Bubble.List aria-live="polite" className="flex-1" items={items.map((item,index) => ({
      key:item.id, role:item.kind === "user" ? "user" : "ai",
      placement:item.kind === "user" ? "end" : "start", variant:item.kind === "user" ? "filled" : "borderless",
      content:item.kind==="batch"? <ExperimentActivity item={item} details={index>=turnStart ? details : linksOnly}/> : item.kind === "experiment" || item.kind==="report" ? <>
        {item.kind==="experiment" ? <ExperimentActivity item={item} details={index>=turnStart ? details : linksOnly}/> :
          <a href={reportLink(item.result_ref)}>{t("openReport")} <code>{item.result_ref}</code></a>}
        {item.result_ref && item.research_kind==="factor_evaluation" &&
          <PrepareFactorBacktest key={item.result_ref} resultRef={item.result_ref} threadUrl={url} onPrepared={refresh}/>}</> :
        item.kind==="question" ? <UserQuestionCard item={item} url={url} refresh={refresh}/> :
        item.kind==="factor-backtest" ? <div><a href={reportLink(item.result_ref)}>{t("backtestSource")} · {item.experiment_id}</a>
          <p>{item.run.period.decision_from} – {item.run.period.decision_to}</p><code>{item.run.data_ref}</code></div> :
        item.kind === "assistant" ? <div aria-label={t("assistant")}><React.Suspense fallback={<p>{item.text}</p>}><AssistantMarkdown content={item.text} /></React.Suspense></div> :
        <><p className="whitespace-pre-wrap">{item.text}</p>{item.failure && <p role="alert">{t("failed")} <code>{item.failure}</code></p>}</>,
    }))} />
    {latest?.running && <p role="status" className="whitespace-pre-wrap text-sm text-muted-foreground">{latest.partial || t("working")}</p>}
    {latest?.queued.map(item=><div key={item.id}><p role="status">{t(latest.running ? "queued" : "paused")}{item.kind==="user" && " · "+item.text}</p>
      {(item.kind==="experiment" || item.kind==="batch") && <ExperimentActivity item={item} details={details}/>}</div>)}
    <div className="flex items-center gap-2">
      <Select value={ref} onValueChange={value => setRef(value ?? "")}>
        <SelectTrigger aria-label={t("chooseReport")}><SelectValue placeholder={t("chooseReport")} /></SelectTrigger>
        <SelectContent>{records.data?.pages.flatMap(p=>p.items).map(item =>
          <SelectItem key={item.result_ref} value={item.result_ref}>{item.name || item.experiment_id} · {item.result_ref}</SelectItem>)}</SelectContent>
      </Select>
      {records.hasNextPage && <Button variant="ghost" disabled={records.isFetchingNextPage} onClick={()=>void records.fetchNextPage()}>{t("moreRecords")}</Button>}
      <Button size="sm" variant="outline" disabled={!ref || attach.isPending} onClick={()=>attach.mutate()}>{t("reference")}</Button>
    </div>
    {attach.isError && <Notice />}
    <p id="research-chat-label" className="text-sm text-foreground">{t("message")}</p>
    <Sender aria-labelledby="research-chat-label" aria-label={t("message")} value={draft}
      disabled={send.isPending} onChange={text=>setDraft(text.slice(0,32000))}
      onSubmit={text=>{if (text.trim() && !send.isPending) send.mutate(text.trim());}}
      suffix={(_, {components:{SendButton}})=><SendButton aria-label={t("send")} disabled={!draft.trim() || send.isPending} />} />
    {send.isError && <Notice />}
  </div></ChatUiProvider>;
}

export default function ProjectConversations() {
  const {t} = useTranslation("projects");
  const search = new URLSearchParams(window.location.search);
  const id = search.get("project") || "", chat = search.get("chat") || "", ref = search.get("attach") || "";
  const [name,setName] = React.useState("");
  const list = useQuery({queryKey:["projects"],queryFn:({signal})=>request<{items:Named[]}>(projects,signal)});
  const base = projects + "/" + encodeURIComponent(id);
  const project = useQuery({queryKey:["project",id],enabled:!!id,queryFn:({signal})=>request<Project>(base,signal)});
  const createProject = useMutation({mutationFn:()=>request<Named>(projects,undefined,"POST",{title:name.trim()}),
    onSuccess:p=>window.location.assign(locationFor(p.id,undefined,ref))});
  const createChat = useMutation({mutationFn:()=>request<{id:string}>(base + "/conversations",undefined,"POST",{}),
    onSuccess:c=>window.location.assign(locationFor(id,c.id,ref))});
  return <div className="grid min-h-[68vh] grid-cols-[15rem_minmax(0,1fr)] border-t">
    <aside className="space-y-5 border-r py-5 pr-4">
      <h2 className="text-sm font-medium">{t("projects")}</h2>
      {list.isError && <Notice retry={()=>void list.refetch()} />}
      <ul className="space-y-1">{list.data?.items.map(p=><li key={p.id}><a aria-current={p.id===id ? "page" : undefined}
        className="block rounded-md px-2 py-1.5 text-sm hover:bg-muted aria-[current=page]:bg-muted"
        href={locationFor(p.id,undefined,ref)}>{p.title}</a></li>)}</ul>
      <form className="space-y-2" onSubmit={e=>{e.preventDefault();if(name.trim()) createProject.mutate();}}>
        <Input aria-label={t("title")} placeholder={t("title")} value={name} maxLength={160} onChange={e=>setName(e.target.value)} />
        <Button type="submit" size="sm" variant="outline" disabled={!name.trim() || createProject.isPending}>{t("create")}</Button>
      </form>
      {createProject.isError && <Notice />}
      {project.data && <><h2 className="text-sm font-medium">{t("chats")}</h2><ul className="space-y-1">{project.data.conversations.map(c=>
        <li key={c.id}><a aria-current={c.id===chat ? "page" : undefined} className="block rounded-md px-2 py-1.5 text-sm hover:bg-muted aria-[current=page]:bg-muted"
          href={locationFor(id,c.id,ref)}>{c.title ?? t("chat")}</a></li>)}</ul>
        <Button variant="outline" size="sm" disabled={createChat.isPending} onClick={()=>createChat.mutate()}>{t("createChat")}</Button>
        {createChat.isError && <Notice />}</>}
    </aside>
    <section className="space-y-5 px-7 py-5">
      <h1 className="text-xl font-medium">{project.data?.title || t("space")}</h1>
      {project.isError ? <Notice retry={()=>void project.refetch()} /> : chat && project.data ?
        <Thread key={chat} url={base + "/conversations/" + encodeURIComponent(chat)} initialRef={ref} projectKey={id} /> :
        <p className="text-sm text-muted-foreground">{id ? t("start") : t("select")}</p>}
      {!chat && !!project.data?.reports.length && <section className="space-y-2"><h2 className="text-sm">{t("reports")}</h2>
        {project.data.reports.map(report=><a className="block font-mono text-sm" key={report.experiment_id}
          href={report.result_ref ? reportLink(report.result_ref) : "/research?" + new URLSearchParams({experiment:report.experiment_id})}>{report.experiment_id}</a>)}</section>}
    </section>
  </div>;
}
