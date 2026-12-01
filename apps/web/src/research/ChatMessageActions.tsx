import { useRef, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { Link, useNavigate } from "react-router";
import { Button } from "../components/ui/button";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "../components/ui/dropdown-menu";
import { Textarea } from "../components/ui/textarea";
import { toast } from "../components/ui/toast";
import { CopyButton } from "../mcp/CopyButton";
import { ConsoleIcon } from "./ConsoleIcon";
import { request } from "./workspace-request";
import { chatLink } from "./console-navigation";
import type { Entry } from "./useConversation";

export async function copyLink(hash="") {
  const link=new URL(location.href);link.hash=hash;
  try { await navigator.clipboard.writeText(link.href);toast.add({title:"已复制链接",type:"success"}); }
  catch { toast.add({title:"复制失败，请重试",type:"error"}); }
}

export function MessageActions({item,edit,project,chat}:{item:Extract<Entry,{text:string}>;edit?:()=>void;project:string;chat:string}) {
  const versions=item.versions;
  const selected=versions?.indexOf(item.version ?? chat) ?? -1;
  return <div className="console-message-actions">
    {versions && selected>=0 && <span className="console-versions">
      {selected>0 && <Link to={chatLink(project,versions[selected-1])} aria-label="上一版"><ConsoleIcon name="chevron-left"/></Link>}
      {selected+1} / {versions.length}
      {selected<versions.length-1 && <Link to={chatLink(project,versions[selected+1])} aria-label="下一版"><ConsoleIcon name="chevron-right"/></Link>}
    </span>}
    <div className="console-message-controls">
      <CopyButton icon={<ConsoleIcon name="copy"/>} text={item.text} label={item.kind==="user"?"复制用户消息":"复制"} iconOnly/>
      {edit && <Button variant="ghost" size="icon-sm" aria-label="编辑消息" onClick={edit}><ConsoleIcon name="edit"/></Button>}
      <DropdownMenu><DropdownMenuTrigger render={<Button variant="ghost" size="icon-sm" aria-label="消息操作"/>}><ConsoleIcon name="more"/></DropdownMenuTrigger>
        <DropdownMenuContent><DropdownMenuItem onClick={()=>void copyLink("message-"+item.id)}><ConsoleIcon name="link"/>复制消息链接</DropdownMenuItem></DropdownMenuContent>
      </DropdownMenu>
    </div>
  </div>;
}

export function EditMessage({url,project,item,cancel,refreshLists}:{url:string;project:string;item:Extract<Entry,{text:string}>;cancel:()=>void;refreshLists:()=>Promise<void>}) {
  const [text,setText]=useState(item.text);
  const attempt=useRef({text:"",id:""});
  const navigate=useNavigate();
  const save=useMutation({mutationFn:async()=>{
    const value=text.trim();
    if(attempt.current.text!==value)attempt.current={text:value,id:crypto.randomUUID()};
    return request<{id:string}>(url+"/revisions",undefined,"POST",{request_id:attempt.current.id,entry_id:item.id,text:value});
  },onSuccess:async result=>{await refreshLists();navigate(chatLink(project,result.id));}});
  return <form className="console-edit-message" onSubmit={e=>{e.preventDefault();if(text.trim()&&!save.isPending)save.mutate();}}>
    <label>编辑消息<Textarea value={text} maxLength={32000} autoFocus onChange={e=>setText(e.target.value)}/></label>
    {save.isError && <small role="alert">未能发送修改，请重试。</small>}
    <div><Button variant="ghost" size="sm" disabled={save.isPending} onClick={cancel}>取消</Button>
      <Button type="submit" size="sm" disabled={save.isPending || !text.trim() || text.trim()===item.text}>发送修改</Button></div>
  </form>;
}
