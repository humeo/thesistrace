import React from "react";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "../i18n";
import { Button } from "../components/ui/button";
import { Input } from "../components/ui/input";
import { Textarea } from "../components/ui/textarea";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "../components/ui/select";
import { request } from "./workspace-request";

type Named = {id:string;title:string};
type Reference = {experiment_id:string;result_ref:string};
type Project = Named & {conversations:Named[];reports:Reference[]};
type Message = {id:number;kind:"user" | "assistant";text:string} | ({id:number;kind:"report"} & Reference);
type History = {messages:Message[];before:number | null;running:boolean;partial:string};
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
    refetchInterval:query => query.state.data?.pages[0].running ? 600 : false,
  });
  const refresh = () => cache.invalidateQueries({queryKey:["conversation",url]});
  const send = useMutation({
    mutationFn:async (text:string) => {
      if (submitted.current?.text !== text) submitted.current = {text,request_id:crypto.randomUUID()};
      return request(url + "/messages",undefined,"POST",submitted.current);
    },
    onSuccess:async () => {submitted.current = null;setDraft("");await refresh();},
  });
  const records = useQuery({queryKey:["experiments"],queryFn:({signal}) =>
    request<{items:{experiment_id:string;name:string;result_ref:string|null}[]}>("/api/experiments",signal)});
  const attach = useMutation({
    mutationFn:() => request(url + "/reports",undefined,"POST",{result_ref:ref}),
    onSuccess:async () => {setRef("");await Promise.all([refresh(),cache.invalidateQueries({queryKey:["project",projectKey]})]);},
  });
  const latest = history.data?.pages[0];
  return <div className="flex min-h-[30rem] flex-col gap-5">
    {history.isError && <Notice retry={() => void history.refetch()} />}
    {history.isPending && <p role="status">{t("loading")}</p>}
    {history.hasNextPage && <Button variant="ghost" size="sm" disabled={history.isFetchingNextPage} onClick={() => void history.fetchNextPage()}>{t("older")}</Button>}
    <ol aria-live="polite" className="flex flex-1 flex-col gap-5">
      {history.data?.pages.slice().reverse().flatMap(page => page.messages).map(item => <li key={item.id}>
        {item.kind === "report" ? <a className="block rounded-lg border bg-card p-3 text-sm" href={reportLink(item.result_ref)}>
          {t("openReport")} <span className="ml-2 font-mono text-xs text-muted-foreground">{item.result_ref}</span></a> :
          <><div className="mb-1 text-xs text-muted-foreground">{item.kind === "user" ? t("you") : t("assistant")}</div>
          <p className="whitespace-pre-wrap text-reading">{item.text}</p></>}
      </li>)}
    </ol>
    {latest?.running && <p role="status" className="whitespace-pre-wrap text-sm text-muted-foreground">{latest.partial || t("working")}</p>}
    <div className="flex items-center gap-2">
      <Select value={ref} onValueChange={value => setRef(value ?? "")}>
        <SelectTrigger aria-label={t("chooseReport")}><SelectValue placeholder={t("chooseReport")} /></SelectTrigger>
        <SelectContent>{records.data?.items.filter(item=>item.result_ref).map(item =>
          <SelectItem key={item.experiment_id} value={item.result_ref!}>{item.name || item.experiment_id}</SelectItem>)}</SelectContent>
      </Select>
      <Button size="sm" variant="outline" disabled={!ref || attach.isPending} onClick={()=>attach.mutate()}>{t("reference")}</Button>
    </div>
    {attach.isError && <Notice />}
    <form className="space-y-2" onSubmit={event=>{event.preventDefault();if(draft.trim() && !send.isPending) send.mutate(draft.trim());}}>
      <Textarea aria-label={t("message")} placeholder={t("message")} maxLength={32000} value={draft}
        disabled={send.isPending} onChange={event=>setDraft(event.target.value)} />
      <Button type="submit" disabled={!draft.trim() || send.isPending}>{t("send")}</Button>
      {send.isError && <Notice />}
    </form>
  </div>;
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
  const createChat = useMutation({mutationFn:()=>request<Named>(base + "/conversations",undefined,"POST",{title:t("chat") + " " + ((project.data?.conversations.length ?? 0)+1)}),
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
          href={locationFor(id,c.id,ref)}>{c.title}</a></li>)}</ul>
        <Button variant="outline" size="sm" disabled={createChat.isPending} onClick={()=>createChat.mutate()}>{t("createChat")}</Button>
        {createChat.isError && <Notice />}</>}
    </aside>
    <section className="space-y-5 px-7 py-5">
      <h1 className="text-xl font-medium">{project.data?.title || t("space")}</h1>
      {project.isError ? <Notice retry={()=>void project.refetch()} /> : chat && project.data ?
        <Thread key={chat} url={base + "/conversations/" + encodeURIComponent(chat)} initialRef={ref} projectKey={id} /> :
        <p className="text-sm text-muted-foreground">{id ? t("start") : t("select")}</p>}
      {!chat && !!project.data?.reports.length && <section className="space-y-2"><h2 className="text-sm">{t("reports")}</h2>
        {project.data.reports.map(report=><a className="block font-mono text-sm" key={report.experiment_id} href={reportLink(report.result_ref)}>{report.experiment_id}</a>)}</section>}
    </section>
  </div>;
}
