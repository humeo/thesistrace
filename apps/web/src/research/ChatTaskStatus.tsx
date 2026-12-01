import { useEffect, useState } from "react";
import { ConsoleIcon, type ConsoleIconName } from "./ConsoleIcon";
import type { History } from "./useConversation";

function Elapsed({start}:{start:number}) {
  const [now,setNow]=useState(Date.now);
  useEffect(()=>{
    const timer=window.setInterval(()=>setNow(Date.now()),1000);
    return ()=>window.clearInterval(timer);
  },[start]);
  return <> · {Math.max(0,Math.floor((now-start)/1000))} 秒</>;
}

export function ChatTaskStatus({state}:{state:History}) {
  const waiting=state.messages.find(item=>item.kind==="question" && !item.answer && !item.closed);
  let label="已完成", icon:ConsoleIconName="check";
  if(waiting){label=waiting.kind==="question" && waiting.mode==="approval" ? "待确认" : "待回答";icon="question";}
  else if(state.running){label="运行中";icon="running";}
  else if(state.failure){label=state.failure==="aborted" ? "已停止" : "执行失败";icon="alert";}
  else if(state.queued.length || state.awaiting_completion){label="等待中";icon="clock";}
  return <span className="console-task-status"><ConsoleIcon name={icon}/>{label}
    {state.running && state.started_at && <Elapsed start={state.started_at}/>}</span>;
}
