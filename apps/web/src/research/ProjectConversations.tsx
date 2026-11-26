import { CaretDown } from "@phosphor-icons/react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { lazy, Suspense, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { Bubble, BubbleContent } from "../components/ui/bubble";
import { Button } from "../components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "../components/ui/collapsible";
import { Message, MessageContent } from "../components/ui/message";
import { ConsoleComposer, type Delivery } from "./ConsoleComposer";
import { PrepareFactorBacktest } from "./FactorBacktestActions";
import { ProjectOverview } from "./ProjectOverview";
import { UserQuestionCard } from "./UserQuestionCard";
import { chatLink, projectApi, standalone } from "./console-navigation";
import { type Activity, type Entry, type QueueItem, useConversation } from "./useConversation";
import { request, RequestFailure } from "./workspace-request";

const ResearchSurface = lazy(()=>import("./ResearchSurface"));
const Markdown = lazy(()=>import("./ConsoleMarkdown"));

function ToolActivity({item}:{item:Activity}) {
  const status = item.status === "done" ? "已完成" : item.status === "failed" ? "失败" : item.status === "waiting" || item.status === "sleeping" ? "等待中" : "执行中";
  return <Collapsible><CollapsibleTrigger render={<Button variant="ghost" size="sm" />}>{item.name} · {status}{item.duration_ms!=null && " · "+(item.duration_ms/1000).toFixed(1)+" 秒"}<CaretDown /></CollapsibleTrigger>
    <CollapsibleContent className="console-tool-output">
      {item.output && <pre>{item.output}</pre>}{item.truncated && <small>部分输出已截断</small>}
      {!item.output && <small>暂无输出</small>}
    </CollapsibleContent>
  </Collapsible>;
}

function TranscriptEntry({item,url,expanded,refresh}:{item:Entry;url:string;expanded:boolean;refresh:()=>Promise<unknown>}) {
  const alignment = item.kind === "user" ? "end" : "start";
  const report = "result_ref" in item ? item.result_ref : null;
  return <Message align={alignment}><MessageContent><Bubble align={alignment} variant={item.kind==="user"?"default":"ghost"}><BubbleContent>
    {item.kind==="user" ? <p className="whitespace-pre-wrap">{item.text}</p> :
      item.kind==="assistant" ? <Suspense fallback={<p>{item.text}</p>}><Markdown text={item.text}/></Suspense> :
      item.kind==="activity" ? <ToolActivity item={item}/> :
      item.kind==="question" ? <UserQuestionCard item={item} url={url} refresh={refresh}/> :
      item.kind==="factor-backtest" ? <div><Link to={"/research?"+new URLSearchParams({report:item.result_ref})}>回测来源 · {item.experiment_id}</Link>
        <p>{item.run.period.decision_from} – {item.run.period.decision_to}</p><code>{item.run.data_ref}</code></div> :
      item.kind==="report" ? <Link to={"/research?"+new URLSearchParams({report:item.result_ref})}>查看报告 · {item.result_ref}</Link> :
      "surface" in item && <Suspense fallback={<p>正在读取研究结果…</p>}><ResearchSurface spec={item.surface} expanded={expanded}/></Suspense>}
    {report && "research_kind" in item && item.research_kind==="factor_evaluation" && <PrepareFactorBacktest resultRef={report} threadUrl={url} onPrepared={refresh}/>}
    {item.kind==="user" && item.failure && <small role="status">{item.failure==="aborted" ? "已停止" : "此消息尚未完成"}</small>}
  </BubbleContent></Bubble></MessageContent></Message>;
}

function Thread({project,chat,initialRef}:{project:string;chat:string;initialRef:string}) {
  const cache = useQueryClient();
  const navigate = useNavigate();
  const base = projectApi(project) + "/conversations";
  const url = chat ? base + "/" + encodeURIComponent(chat) : null;
  const {query, older, reconnecting} = useConversation(url);
  const state = query.data;
  const [draft,setDraft] = useState("");
  const [report,setReport] = useState(initialRef);
  const createId = useRef(crypto.randomUUID());
  const attempt = useRef<{input:string;id:string}|null>(null);
  const resumeId = useRef(crypto.randomUUID());
  const active = useRef(true);
  const scroll = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const previousHeight = useRef(0);
  const attached = useRef("");
  useEffect(()=>{ active.current=true;return ()=>{active.current=false;}; },[]);
  useEffect(()=>{
    if (!draft) return;
    const warn=(e:BeforeUnloadEvent)=>{e.preventDefault();e.returnValue="";};
    window.addEventListener("beforeunload",warn);
    return ()=>window.removeEventListener("beforeunload",warn);
  },[draft]);
  const refresh = () => cache.invalidateQueries({queryKey:["conversation",url]});
  async function refreshLists() {
    await Promise.all([cache.invalidateQueries({queryKey:["conversations"]}),cache.invalidateQueries({queryKey:["project",project]})]);
  }
  const action = useMutation({mutationFn:async (operation:()=>Promise<void>)=>operation()});
  function send(mode:Delivery) {
    const text=draft.trim();
    if (!text || action.isPending) return;
    action.mutate(async ()=>{
      const targetId=chat || (await request<{id:string}>(base,undefined,"POST",{request_id:createId.current})).id;
      const target=base + "/" + encodeURIComponent(targetId);
      if (report && attached.current!==report) {
        await request(target+"/reports",undefined,"POST",{result_ref:report});
        attached.current=report;
      }
      const identity=JSON.stringify([text, mode]);
      if (attempt.current?.input!==identity) attempt.current={input:identity,id:crypto.randomUUID()};
      await request(target+"/messages",undefined,"POST",{request_id:attempt.current.id,text,delivery:mode});
      attempt.current=null;
      if (active.current) {
        setDraft(current=>current.trim()===text?"":current);
        setReport("");
        if (!chat || initialRef) navigate(chatLink(project,targetId),{replace:true});
      }
      if(chat)await refresh();
      await refreshLists();
    });
  }
  function stop() {
    action.mutate(async ()=>{
      const result=await request<{withdrawn:string[]}>(url+"/stop",undefined,"POST");
      setDraft(text=>[...result.withdrawn,text].filter(Boolean).join("\n"));
      await refresh();await refreshLists();
    });
  }
  function updateQueue(command:"steer"|"withdraw"|"edit",item:Extract<QueueItem,{kind:"user"}>) {
    action.mutate(async ()=>{
      try {
        await request(url+"/queue/"+(command==="edit"?"withdraw":command),undefined,"POST",{id:item.id});
        if(command==="edit")setDraft(text=>[item.text,text].filter(Boolean).join("\n"));
      } finally { await refresh(); }
    });
  }
  useLayoutEffect(()=>{
    if(!scroll.current)return;
    if(previousHeight.current){scroll.current.scrollTop+=scroll.current.scrollHeight-previousHeight.current;previousHeight.current=0;}
    else if(follow.current)scroll.current.scrollTop=scroll.current.scrollHeight;
  },[state]);
  const messages = state?.messages ?? [];
  const lastTurn = messages.map(item=>item.kind==="user" || ("starts_turn" in item && !!item.starts_turn)).lastIndexOf(true);
  const error = action.error instanceof RequestFailure && action.error.status===409 ?
    "会话状态已更新，请核对消息队列。" : "操作失败，请重试。";
  const composer = <><ConsoleComposer draft={draft} setDraft={setDraft} busy={action.isPending || (!!url && !state)}
    running={!!state?.running} queue={state?.queued ?? []} send={send} stop={stop} updateQueue={updateQueue} report={report}
    chooseReport={url ? ref=>action.mutate(async()=>{await request(url+"/reports",undefined,"POST",{result_ref:ref});await refresh();}) : undefined}/>
    {action.isError && <p role="alert" className="console-error">{error}</p>}</>;
  if (!url) return <section className="console-new"><div><h1>今天想研究什么？</h1>{composer}</div></section>;
  return <section className="console-thread">
    <div className="console-transcript" ref={scroll} onScroll={event=>{const el=event.currentTarget;follow.current=el.scrollHeight-el.scrollTop-el.clientHeight<64;}}>
      <div className="console-transcript-inner">
        {query.isError && <p role="alert">无法打开会话。<Button variant="ghost" onClick={()=>void query.refetch()}>重试</Button></p>}
        {query.isPending && <p role="status">正在打开会话…</p>}
        {state?.before && <Button variant="ghost" disabled={older.isPending} onClick={()=>{
          previousHeight.current=scroll.current?.scrollHeight ?? 0;older.mutate(state.before!);
        }}>查看更早消息</Button>}
        {older.isError && <p role="alert">未能读取更早消息。</p>}
        {messages.map((item,index)=><TranscriptEntry key={item.id} item={item} url={url} expanded={index>=lastTurn} refresh={refresh}/>)}
        {state && !state.running && !state.failure && (state.queued.length > 0 || state.awaiting_completion) &&
          <p className="text-muted-foreground" role="status">{state.queued.length ? "已受理，等待执行" : "研究已受理，正在等待结果。"}</p>}
        {state?.running && <div role="status">{state.partial ?
          <Suspense fallback={<p>{state.partial}</p>}><Markdown text={state.partial}/></Suspense> :
          (state.activities.length ? null : <span className="text-muted-foreground">正在思考…</span>)}</div>}
        {state?.activities.map(item=><ToolActivity key={item.call_id} item={item}/>)}
        {state?.queued.filter(item=>item.kind!=="user").map(item=><Suspense key={item.id}><ResearchSurface spec={item.surface} expanded/></Suspense>)}
        {state?.failure && <div role="status">{state.failure==="aborted" ? "已停止" : "执行失败 · "+state.failure}
          {state.can_continue && <Button size="sm" variant="outline" disabled={action.isPending} onClick={()=>action.mutate(async()=>{
            await request(url+"/continue",undefined,"POST",{request_id:resumeId.current});resumeId.current=crypto.randomUUID();await refresh();
          })}>继续</Button>}</div>}
        {reconnecting && <p role="status">正在重新连接…</p>}
      </div>
    </div>
    <div className="console-thread-footer">{composer}</div>
  </section>;
}

export default function ProjectConversations() {
  const [params] = useSearchParams();
  const project = params.get("project") || standalone;
  const chat = params.get("chat") || "";
  const attach = params.get("attach") || "";
  if (project!==standalone && !chat && params.get("new")!=="1") return <ProjectOverview key={project} id={project} attach={attach}/>;
  return <Thread key={JSON.stringify([project,chat,attach])} project={project} chat={chat} initialRef={attach}/>;
}
