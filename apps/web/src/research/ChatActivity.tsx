import { useState } from "react";
import { Button } from "../components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "../components/ui/collapsible";
import type { Activity } from "./useConversation";
import { ConsoleIcon } from "./ConsoleIcon";

const names:Record<string,string> = {read_result:"读取研究报告",present_findings:"整理研究结果",run_experiment:"运行研究实验"};
export function ChatActivity({items,running,duration}:{items:Activity[];running:boolean;duration?:number}) {
  const [expanded,setExpanded] = useState<boolean>();
  const done=items.filter(item=>item.status==="done").length;
  const failed=items.some(item=>item.status==="failed");
  const active=items.find(item=>!["done","failed"].includes(item.status));
  const open=expanded ?? running;
  return <Collapsible open={open} onOpenChange={setExpanded} className="console-activity">
    <CollapsibleTrigger render={<Button size="sm" variant="ghost" />}>
      <ConsoleIcon name={running ? "running" : failed ? "alert" : "check"}/>
      {running ? (active && names[active.name]) || "执行过程" : failed ? "执行过程 · 失败" : duration!=null ? "用时 "+Math.max(0,Math.round(duration/1000))+" 秒" : "执行过程"}
      <ConsoleIcon name="down"/>{running && <small>已完成 {done} / {items.length}</small>}
    </CollapsibleTrigger>
    <CollapsibleContent><ul>{items.map(item=>{
      const waiting=item.status==="waiting" || item.status==="sleeping";
      const glyph=item.status==="done" ? "document" : item.status==="failed" ? "alert" : waiting ? "clock" : "running";
      return <li key={item.call_id}><ConsoleIcon name={glyph}/><div>
        <strong>{names[item.name] ?? item.name}</strong><small>{item.status==="failed" ? "失败" : item.status==="done" ? "已完成" : waiting ? "等待中" : "执行中"}</small>
        {item.output && <pre className="console-tool-output">{item.output}</pre>}
        {item.truncated && <small>部分输出已截断</small>}
      </div></li>;
    })}</ul></CollapsibleContent>
  </Collapsible>;
}
