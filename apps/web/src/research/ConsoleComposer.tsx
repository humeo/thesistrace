import { ArrowBendDownRight, ArrowUp, CaretDown, DotsThree, FileText, Trash } from "@phosphor-icons/react";
import { useInfiniteQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Button } from "../components/ui/button";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "../components/ui/dropdown-menu";
import { Popover, PopoverContent, PopoverTrigger } from "../components/ui/popover";
import { Textarea } from "../components/ui/textarea";
import type { QueueItem } from "./useConversation";
import { request } from "./workspace-request";

export type Delivery = "message" | "followUp" | "steer";

export function ReportChooser({ onPick, busy }: { onPick: (ref: string) => void; busy: boolean }) {
  const [open, setOpen] = useState(false);
  const query = useInfiniteQuery({queryKey:["report-references"],enabled:open,initialPageParam:null as string | null,
    queryFn:({pageParam,signal}) => request<{items:{name:string;experiment_id:string;result_ref:string}[];next_cursor:string|null}>(
      "/api/workspace/report-references" + (pageParam ? "?" + new URLSearchParams({cursor:pageParam}) : ""),signal),
    getNextPageParam:page => page.next_cursor});
  return <Popover open={open} onOpenChange={setOpen}><PopoverTrigger render={<Button variant="ghost" size="icon-sm" aria-label="引用研究报告" disabled={busy} />}><FileText /></PopoverTrigger>
    <PopoverContent align="start" aria-label="可引用的研究报告" className="max-h-80 overflow-y-auto">
      {query.isError && <Button variant="ghost" onClick={()=>void query.refetch()}>重新读取报告</Button>}
      {query.isPending && <p role="status">正在读取报告…</p>}
      {query.data?.pages[0].items.length === 0 && <p>暂无可引用的报告</p>}
      {query.data?.pages.flatMap(page=>page.items).map(item=><Button variant="ghost" key={item.result_ref}
        className="justify-start" onClick={()=>{setOpen(false);onPick(item.result_ref);}}>{item.name || item.experiment_id} · {item.result_ref}</Button>)}
      {query.hasNextPage && <Button variant="ghost" onClick={()=>void query.fetchNextPage()}>更多报告</Button>}
    </PopoverContent>
  </Popover>;
}

export function ConsoleComposer({ draft, setDraft, running, busy, queue, send, stop, updateQueue, chooseReport, report }: {
  draft: string; setDraft: (value:string)=>void; running: boolean; busy: boolean; queue: QueueItem[];
  send: (mode:Delivery)=>void; stop: ()=>void; updateQueue: (action:"steer"|"withdraw"|"edit", item:Extract<QueueItem,{kind:"user"}>)=>void;
  chooseReport?: (ref:string)=>void; report?: string;
}) {
  const disabled = busy || !draft.trim();
  const sendDefault = () => { if (!disabled) send(running ? "followUp" : "message"); };
  return <div className="console-compose-area">
    {queue.filter(item=>item.kind==="user").map(item=><div key={item.id} className="console-queued">
      <ArrowBendDownRight aria-hidden="true"/><span className="min-w-0 flex-1 truncate">{item.text}</span>
      {running && item.mode === "followUp" && <Button size="xs" variant="ghost" disabled={busy} onClick={()=>updateQueue("steer",item)}>Steer</Button>}
      {item.mode === "steer" && <small role="status">等待补充当前任务</small>}
      <Button size="icon-xs" variant="ghost" aria-label="撤回这条消息" disabled={busy} onClick={()=>updateQueue("withdraw",item)}><Trash /></Button>
      <DropdownMenu><DropdownMenuTrigger render={<Button size="icon-xs" variant="ghost" aria-label="排队消息操作" />}><DotsThree /></DropdownMenuTrigger>
        <DropdownMenuContent><DropdownMenuItem disabled={busy} onClick={()=>updateQueue("edit",item)}>移回输入框编辑</DropdownMenuItem></DropdownMenuContent>
      </DropdownMenu>
    </div>)}
    <form className="console-composer" onSubmit={event=>{event.preventDefault();sendDefault();}}>
      {report && <span className="console-attached"><FileText />引用报告 · {report}</span>}
      <Textarea rows={2} maxLength={32000} aria-label="消息" placeholder={running ? "补充你想比较的内容…" : "输入你的问题…"}
        value={draft} onChange={event=>setDraft(event.target.value)} onKeyDown={event=>{
          if(event.key==="Enter" && !event.shiftKey && !event.nativeEvent.isComposing && event.nativeEvent.keyCode!==229) {
            event.preventDefault();sendDefault();
          }
        }} />
      <div className="console-composer-controls">
        {chooseReport && <ReportChooser onPick={chooseReport} busy={busy}/>}
        <span className="flex-1" />
        {running ? <>
          <div className="console-split-send"><Button type="submit" size="sm" variant="ghost" disabled={disabled}>排到下一轮</Button>
            <DropdownMenu><DropdownMenuTrigger render={<Button size="icon-xs" variant="ghost" aria-label="选择发送方式" />}><CaretDown /></DropdownMenuTrigger>
              <DropdownMenuContent><DropdownMenuItem disabled={disabled} onClick={()=>send("followUp")}>排到下一轮 · Follow Up</DropdownMenuItem>
                <DropdownMenuItem disabled={disabled} onClick={()=>send("steer")}>补充当前任务 · Steer</DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          </div>
          <Button size="sm" variant="outline" disabled={busy} onClick={stop}>停止</Button>
        </> : <Button className="console-send" type="submit" size="icon-sm" aria-label="发送" disabled={disabled}><ArrowUp /></Button>}
      </div>
    </form>
  </div>;
}
