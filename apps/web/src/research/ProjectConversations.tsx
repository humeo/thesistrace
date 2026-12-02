import { createPortal } from "react-dom";
import { ConsoleIcon } from "./ConsoleIcon";
import { ChatTaskStatus } from "./ChatTaskStatus";
import { ChatActivity } from "./ChatActivity";
import { copyLink, EditMessage, MessageActions } from "./ChatMessageActions";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "../components/ui/dropdown-menu";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { lazy, Suspense, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Link, useNavigate, useOutletContext, useSearchParams } from "react-router";
import { Bubble, BubbleContent } from "../components/ui/bubble";
import { useChatDraft, type Material } from "./chat-draft";
import { ChatMaterials, materialItems } from "./ChatMaterials";
import { Button } from "../components/ui/button";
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

function TranscriptEntry({item,url,expanded,refresh,project,chat,running,refreshLists}:{item:Entry;url:string;expanded:boolean;refresh:()=>Promise<unknown>;
  project:string;chat:string;running:boolean;refreshLists:()=>Promise<void>}) {
  const [editing,setEditing]=useState(false);
  if (editing && item.kind==="user") return <EditMessage url={url} item={item} project={project} cancel={()=>setEditing(false)} refreshLists={refreshLists}/>;
  const alignment = item.kind === "user" ? "end" : "start";
  const report = "result_ref" in item ? item.result_ref : null;
  return <Message id={"message-"+item.id} align={alignment}><MessageContent><Bubble align={alignment} variant={item.kind==="user"?"default":"ghost"}><BubbleContent>
    {item.kind==="user" ? <>{item.steered && <small>已补充当前任务</small>}{item.materials && <ChatMaterials items={materialItems(item.materials)}/>}<p className="whitespace-pre-wrap">{item.text}</p></> :
      item.kind==="assistant" ? <Suspense fallback={<p>{item.text}</p>}><Markdown text={item.text}/></Suspense> :
      item.kind==="question" ? <UserQuestionCard item={item} url={url} refresh={refresh}/> :
      item.kind==="factor-backtest" ? <div><Link to={"/research?"+new URLSearchParams({report:item.result_ref})}>回测来源 · {item.experiment_id}</Link>
        <p>{item.run.period.decision_from} – {item.run.period.decision_to}</p><span>开跑时使用当前行情</span></div> :
      item.kind==="report" ? <Link to={"/research?"+new URLSearchParams({report:item.result_ref})}>查看报告 · {item.result_ref}</Link> :
      "surface" in item && <Suspense fallback={<p>正在读取研究结果…</p>}><ResearchSurface spec={item.surface} expanded={expanded}/></Suspense>}
    {report && "research_kind" in item && item.research_kind==="factor_evaluation" && <PrepareFactorBacktest resultRef={report} threadUrl={url} onPrepared={refresh}/>}
    {item.kind==="user" && item.failure && <small role="status">{item.failure==="aborted" ? "已停止" : "此消息尚未完成"}</small>}
  </BubbleContent></Bubble>
    {(item.kind==="assistant" || (item.kind==="user" && !running)) && <MessageActions item={item} chat={chat} project={project}
      edit={!running && item.can_edit ? ()=>setEditing(true) : undefined}/>}
  </MessageContent></Message>;
}

function Thread({project,chat,initialRef}:{project:string;chat:string;initialRef:string}) {
  const cache = useQueryClient();
  const navigate = useNavigate();
  const base = projectApi(project) + "/conversations";
  const url = chat ? base + "/" + encodeURIComponent(chat) : null;
  const {query, older, reconnecting} = useConversation(url);
  const state = query.data;
  const {owner,headerTools,projectTitle} = useOutletContext<{owner:string;headerTools:HTMLDivElement|null;projectTitle?:string}>();
  const draft = useChatDraft(JSON.stringify([owner,project,chat]));
  const [report,setReport] = useState(initialRef);
  const createId = useRef(crypto.randomUUID());
  const attempt = useRef<{input:string;id:string}|null>(null);
  const resumeId = useRef(crypto.randomUUID());
  const active = useRef(true);
  const scroll = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  const [away,setAway]=useState(false);
  const requestedPage = useRef<number | null>(null);
  const attached = useRef("");
  useEffect(()=>{ active.current=true;return ()=>{active.current=false;}; },[]);
  const refresh = () => cache.invalidateQueries({queryKey:["conversation",url]});
  async function refreshLists() {
    await Promise.all([cache.invalidateQueries({queryKey:["conversations"]}),cache.invalidateQueries({queryKey:["project",project]})]);
  }
  const action = useMutation({mutationFn:async (operation:()=>Promise<void>)=>operation()});
  function send(mode:Delivery) {
    const text=draft.text.trim();
    const files=draft.files;
    const materialIds=files.flatMap(file=>file.material ? [file.material.id] : []);
    if ((!text && !files.length) || materialIds.length!==files.length || action.isPending) return;
    action.mutate(async ()=>{
      const targetId=chat || (await request<{id:string}>(base,undefined,"POST",{request_id:createId.current})).id;
      const target=base + "/" + encodeURIComponent(targetId);
      if (report && attached.current!==report) {
        await request(target+"/reports",undefined,"POST",{result_ref:report});
        attached.current=report;
      }
      const identity=JSON.stringify([text, mode, materialIds]);
      if (attempt.current?.input!==identity) attempt.current={input:identity,id:crypto.randomUUID()};
      await request(target+"/messages",undefined,"POST",{request_id:attempt.current.id,text,delivery:mode,...(files.length && {material_ids:materialIds})});
      attempt.current=null;
      draft.clearSent(text,files);
      if (active.current) {
        setReport("");
        if (!chat || initialRef) navigate(chatLink(project,targetId),{replace:true});
      }
      if(chat)await refresh();
      await refreshLists();
    });
  }
  function stop() {
    action.mutate(async ()=>{
      const result=await request<{withdrawn:string[];materials?:Material[]}>(url+"/stop",undefined,"POST");
      draft.restore(result.withdrawn.join("\n"),result.materials);
      await refresh();await refreshLists();
    });
  }
  function updateQueue(command:"steer"|"withdraw"|"edit",item:Extract<QueueItem,{kind:"user"}>) {
    action.mutate(async ()=>{
      try {
        await request(url+"/queue/"+(command==="edit"?"withdraw":command),undefined,"POST",{id:item.id});
        if(command==="edit")draft.restore(item.text,item.materials);
      } finally { await refresh(); }
    });
  }
  useLayoutEffect(()=>{
    const el=scroll.current;
    if(!el)return;
    if(requestedPage.current!==null && state?.before!==requestedPage.current) {
      el.scrollTop=0;
      follow.current=el.scrollHeight-el.scrollTop-el.clientHeight<64;
      setAway(!follow.current);
      requestedPage.current=null;
    } else if(requestedPage.current===null && follow.current)el.scrollTop=el.scrollHeight;
  },[state]);
  const messages = state?.messages ?? [];
  const lastTurn = messages.map(item=>item.kind==="user" || ("starts_turn" in item && !!item.starts_turn)).lastIndexOf(true);
  const blocks:(Entry | {kind:"steps";id:number;items:Activity[];running:boolean;duration?:number})[]=[];
  let started:number|undefined;
  for (const [index,item] of messages.entries()) {
    if(item.kind==="user") started=item.timestamp;
    if(item.kind!=="activity"){blocks.push(item);continue;}
    const previous=blocks.at(-1);
    if(previous?.kind==="steps") previous.items.push(item);
    else blocks.push({kind:"steps",id:item.id,items:[item],running:false});
    const block=blocks.at(-1);
    if(block?.kind==="steps"){
      if (item.timestamp!=null && started!=null) block.duration=item.timestamp-started;
      block.running=!!state?.running && index===messages.length-1 && index>=lastTurn;
    }
  }
  if(state?.activities.length){
    const tail=blocks.at(-1);
    if(tail?.kind==="steps"){tail.items.push(...state.activities.filter(item=>!tail.items.some(other=>other.call_id===item.call_id)));tail.running=true;}
    else blocks.push({kind:"steps",id:-1,items:state.activities,running:true});
  }
  const jumpToEarlier = () => {
    const el=scroll.current;
    if(!el || older.isPending)return;
    if(!state?.before) {el.scrollTop=0;return;}
    requestedPage.current=state.before;
    older.mutate(state.before,{onError:()=>{requestedPage.current=null;}});
  };
  const anchor=window.location.hash.match(/^#message-(\d+)$/)?.[1];
  const jumped=useRef("");
  useEffect(()=>{
    if(!anchor || !state || jumped.current===anchor)return;
    const element=document.getElementById("message-"+anchor);
    if(element){element.scrollIntoView({block:"center"});follow.current=false;jumped.current=anchor;}
    else if(state.before && Number(anchor)<(messages[0]?.id??Infinity) && !older.isPending && !older.isError) older.mutate(state.before);
  },[anchor,state,messages,older]);
  const error = action.error instanceof RequestFailure && action.error.status===409 ?
    "会话状态已更新，请核对消息队列。" : action.error instanceof RequestFailure && action.error.status===422 && draft.files.length ?
    "材料无法发送，请检查文件格式和大小。" : action.error instanceof RequestFailure && action.error.status===404 && draft.files.length ?
    "会话或附件已失效。请重新打开会话，或移除失效的附件后重新上传。" : "操作失败，请重试。";
  const composer = <><ConsoleComposer draft={draft} existing={!!chat} busy={action.isPending || (!!url && !state)}
    running={!!state?.running} queue={state?.queued ?? []} send={send} stop={stop} updateQueue={updateQueue} report={report}
    chooseReport={url ? ref=>action.mutate(async()=>{await request(url+"/reports",undefined,"POST",{result_ref:ref});await refresh();}) : setReport}/>
    {action.isError && <p role="alert" className="console-error">{error}</p>}</>;
  if (!url) return <section className={"console-new"+(project!==standalone?" console-project-new":"")}><div>
    {project!==standalone && projectTitle && <p className="console-project-context"><ConsoleIcon name="folder"/>{projectTitle}</p>}
    <h1>{project===standalone ? "今天想研究什么？" : "在这个项目里研究什么？"}</h1>{composer}</div></section>;
  return <section className="console-thread">
    {headerTools && state && createPortal(<><ChatTaskStatus state={state}/>
      <DropdownMenu><DropdownMenuTrigger render={<Button variant="ghost" size="icon-sm" aria-label="会话操作"/>}><ConsoleIcon name="more"/></DropdownMenuTrigger>
        <DropdownMenuContent align="end"><DropdownMenuItem onClick={()=>void copyLink()}><ConsoleIcon name="link"/>复制会话链接</DropdownMenuItem>
          <DropdownMenuItem disabled={older.isPending || (!state.before && messages.length<2)} onClick={jumpToEarlier}><ConsoleIcon name="history"/>查看更早消息</DropdownMenuItem></DropdownMenuContent></DropdownMenu></>,headerTools)}
    <div className="console-transcript" ref={scroll} onScroll={event=>{const el=event.currentTarget;follow.current=el.scrollHeight-el.scrollTop-el.clientHeight<64;setAway(!follow.current);}}>
      <div className="console-transcript-inner">
        {query.isError && <p role="alert">无法打开会话。<Button variant="ghost" onClick={()=>void query.refetch()}>重试</Button></p>}
        {query.isPending && <p role="status">正在打开会话…</p>}
        {state?.before && <Button variant="ghost" disabled={older.isPending} onClick={jumpToEarlier}>查看更早消息</Button>}
        {older.isError && <p role="alert">未能读取更早消息。</p>}
        {blocks.map(item=>item.kind==="steps" ? <ChatActivity key={item.id} items={item.items} duration={item.duration} running={item.running}/> :
          <TranscriptEntry key={item.id} item={item} url={url} expanded={item.id>=(messages[lastTurn]?.id??0)} refresh={refresh}
            project={project} chat={chat} running={!!state?.running} refreshLists={async()=>{await cache.invalidateQueries({queryKey:["conversation"]});await refreshLists();}}/>)}
        {state && !state.running && !state.failure && (state.queued.length > 0 || state.awaiting_completion) &&
          <p className="text-muted-foreground" role="status">{state.queued.length ? "已受理，等待执行" : "研究已受理，正在等待结果。"}</p>}
        {state?.running && <div role="status">{state.partial ?
          <Suspense fallback={<p>{state.partial}</p>}><Markdown text={state.partial}/></Suspense> :
          (state.activities.length ? null : <span className="text-muted-foreground">正在思考…</span>)}</div>}
        {state?.queued.map(item=>item.kind==="user" && item.mode==="steer" && <p role="status" key={item.id} className="console-steered">已补充当前任务 · {item.text || item.materials?.map(m=>m.name).join("、")}</p>)}
        {state?.queued.filter(item=>item.kind!=="user").map(item=><Suspense key={item.id}><ResearchSurface spec={item.surface} expanded/></Suspense>)}
        {state?.failure && <div role="status">{state.failure==="aborted" ? "已停止" : "执行失败 · "+state.failure}
          {state.can_continue && <Button size="sm" variant="outline" disabled={action.isPending} onClick={()=>action.mutate(async()=>{
            await request(url+"/continue",undefined,"POST",{request_id:resumeId.current});resumeId.current=crypto.randomUUID();await refresh();
          })}>继续</Button>}</div>}
        {reconnecting && <p role="status">正在重新连接…</p>}
      </div>
    </div>
    <div className="console-thread-footer">{away && <div className="console-latest">
      <span>当前会话还有更新的消息。</span><Button variant="ghost" size="sm" onClick={()=>{if(scroll.current)scroll.current.scrollTop=scroll.current.scrollHeight;}}>回到最新</Button>
    </div>}{composer}</div>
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
