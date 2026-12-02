import limits from "../../shared/chat-material-limits.json";
import { ConsoleIcon } from "./ConsoleIcon";
import { Input } from "../components/ui/input";
import { toast } from "../components/ui/toast";
import { ChatMaterials } from "./ChatMaterials";
import type { useChatDraft } from "./chat-draft";
import { useInfiniteQuery } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { Button } from "../components/ui/button";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "../components/ui/dropdown-menu";
import { Popover, PopoverContent, PopoverTrigger } from "../components/ui/popover";
import { Textarea } from "../components/ui/textarea";
import type { QueueItem } from "./useConversation";
import { request } from "./workspace-request";

export type Delivery = "message" | "followUp";

function ReportChooser({ onPick, open, setOpen, anchor }: { onPick: (ref: string) => void; open:boolean; setOpen:(value:boolean)=>void; anchor:React.ReactElement }) {
  const query = useInfiniteQuery({queryKey:["report-references"],enabled:open,initialPageParam:null as string | null,
    queryFn:({pageParam,signal}) => request<{items:{name:string;experiment_id:string;result_ref:string}[];next_cursor:string|null}>(
      "/api/workspace/report-references" + (pageParam ? "?" + new URLSearchParams({cursor:pageParam}) : ""),signal),
    getNextPageParam:page => page.next_cursor});
  return <Popover open={open} onOpenChange={setOpen}><PopoverTrigger render={anchor} />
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

export function ConsoleComposer({ draft, running, busy, queue, send, stop, updateQueue, chooseReport, report, existing }: {
  draft:ReturnType<typeof useChatDraft>; running:boolean; busy:boolean; queue:QueueItem[];
  send:(mode:Delivery)=>void; stop:()=>void; updateQueue:(action:"steer"|"withdraw"|"edit",item:Extract<QueueItem,{kind:"user"}>)=>void;
  chooseReport:(ref:string)=>void; report:string; existing:boolean;
}) {
  const fileInput = useRef<HTMLInputElement>(null);
  const [reportOpen,setReportOpen] = useState(false);
  const [dragging,setDragging] = useState(false);
  const isReady = draft.files.every(f=>!!f.material && !f.removing);
  const hasPayload = !!draft.text.trim() || draft.files.length>0;
  const oversize = draft.files.length>limits.maxFiles || draft.files.reduce((total,f)=>total+(f.material?.size ?? f.file?.size ?? 0),0)>limits.maxUploadBytes;
  const textTooLarge = draft.files.reduce((total,f)=>total+(f.material && !f.material.type.startsWith("image/") ? f.material.size : 0),0)>limits.maxTextBytes;
  const disabled = busy || !hasPayload || !isReady || oversize || textTooLarge;
  const sendDefault = () => { if (!disabled) send(running ? "followUp" : "message"); };
  const rows = queue.filter(item=>item.kind==="user" && item.mode!=="steer");
  function pick(images:boolean) {
    if (!fileInput.current) return;
    fileInput.current.accept=images ? "image/png,image/jpeg,image/webp" : ".csv,.txt,.md,.json";
    fileInput.current.click();
  }
  return <div className="console-compose-area">
    {rows.length>0 && <div className="console-queue" aria-label="已排队的消息">{rows.map(item=>item.kind==="user" && <div key={item.id} className="console-queued">
      <ConsoleIcon name="clock"/><span className="min-w-0 flex-1 truncate">{item.text || item.materials?.map(m=>m.name).join("、")}</span>
      {running && item.mode==="followUp" && <Button size="sm" variant="ghost" disabled={busy} onClick={()=>updateQueue("steer",item)}><ConsoleIcon name="steer"/>补充当前任务</Button>}
      <Button size="icon-sm" variant="ghost" aria-label="撤回这条消息" disabled={busy} onClick={()=>updateQueue("withdraw",item)}><ConsoleIcon name="trash"/></Button>
      <DropdownMenu><DropdownMenuTrigger render={<Button size="icon-sm" variant="ghost" aria-label="排队消息操作" />}><ConsoleIcon name="more"/></DropdownMenuTrigger>
        <DropdownMenuContent align="end"><DropdownMenuItem disabled={busy} onClick={()=>updateQueue("edit",item)}>移回输入框编辑</DropdownMenuItem></DropdownMenuContent>
      </DropdownMenu>
    </div>)}</div>}
    <form className="console-composer" onSubmit={event=>{event.preventDefault();sendDefault();}}
      onDragOver={event=>{if(event.dataTransfer.types.includes("Files")){event.preventDefault();setDragging(true);}}}
      onDragLeave={event=>{if (!event.currentTarget.contains(event.relatedTarget as Node)) setDragging(false);}}
      onDrop={event=>{if(!event.dataTransfer.files.length)return;event.preventDefault();setDragging(false);draft.add(Array.from(event.dataTransfer.files));}}
      onPaste={event=>{if(event.clipboardData.files.length){event.preventDefault();draft.add(Array.from(event.clipboardData.files));}}}>
      {dragging && <div className="console-drop-hint"><ConsoleIcon name="upload"/>松开鼠标以添加图片或文件</div>}
      <ChatMaterials items={draft.files} remove={id=>void draft.remove(id).catch(()=>{
        toast.add({title:"未能移除材料，请重试",type:"error"});
      })} retry={draft.retry}/>
      {oversize && <small role="alert">一条消息最多可附 8 个文件，合计 8 MB。</small>}
      {textTooLarge && <small role="alert">文本材料合计超过 256 KB。</small>}
      {report && <span className="console-attached"><ConsoleIcon name="document"/>引用报告 · {report}</span>}
      <Textarea rows={1} maxLength={32000} aria-label="消息" placeholder={running ? "补充你想比较的内容…" : existing ? "继续追问…" : "输入你的问题…"}
        value={draft.text} onChange={event=>draft.setText(event.target.value)} onKeyDown={event=>{
          if(event.key==="Enter" && !event.shiftKey && !event.nativeEvent.isComposing && event.nativeEvent.keyCode!==229) {
            event.preventDefault();sendDefault();
          }
        }} />
      <div className="console-composer-controls">
        <Input ref={fileInput} type="file" className="hidden" tabIndex={-1} multiple aria-label="选择材料" onChange={event=>{
          draft.add(Array.from(event.target.files ?? []));event.target.value="";
        }}/>
        {!running && <DropdownMenu><DropdownMenuTrigger render={<Button type="button" className="console-add" variant="outline" size="icon-sm" aria-label="添加材料"/>}><ConsoleIcon name="plus"/></DropdownMenuTrigger>
          <DropdownMenuContent side="top" align="start">
            <DropdownMenuItem onClick={()=>pick(true)}><ConsoleIcon name="image"/>添加图片</DropdownMenuItem>
            <DropdownMenuItem onClick={()=>pick(false)}><ConsoleIcon name="file"/>上传文件</DropdownMenuItem>
            <DropdownMenuItem onClick={()=>setReportOpen(true)}><ConsoleIcon name="document"/>引用研究报告</DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>}
        {existing && !running && hasPayload && isReady && (draft.restored || draft.saved) && <small className="console-draft-state"><ConsoleIcon name="check"/>{draft.restored ? "草稿已恢复" : "草稿已保存"}</small>}
        {reportOpen && <ReportChooser open={reportOpen} setOpen={setReportOpen} onPick={chooseReport} anchor={<span/>}/>}
        <span className="flex-1"/>
        {running && <Button type="button" className="console-send" size="icon-sm" aria-label="停止" title="停止" disabled={busy} onClick={stop}><ConsoleIcon name="stop"/></Button>}
        {(!running || hasPayload) && <Button className="console-send" type="submit" size="icon-sm" aria-label="发送" title="发送" disabled={disabled}><ConsoleIcon name="send"/></Button>}
      </div>
    </form>
  </div>;
}
