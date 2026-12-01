import { ConsoleIcon } from "./ConsoleIcon";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useLocation, useNavigate, useSearchParams } from "react-router";
import { Button } from "../components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "../components/ui/dialog";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "../components/ui/dropdown-menu";
import { Input } from "../components/ui/input";
import { projectApi, type ChatLink } from "./console-navigation";
import { request } from "./workspace-request";

export function ConversationActions({chat}:{chat:ChatLink}) {
  const [rename,setRename]=useState(false);
  const [title,setTitle]=useState(chat.title??"");
  const navigate=useNavigate();
  const [params]=useSearchParams();
  const {pathname}=useLocation();
  const cache=useQueryClient();
  const url=projectApi(chat.project)+"/conversations/"+encodeURIComponent(chat.id);
  const save=useMutation({mutationFn:async(action:"delete"|"rename")=>{
    if(action==="delete") {
      await request(url,undefined,"DELETE");
      if(pathname==="/workspace" && params.get("chat")===chat.id)navigate("/workspace?view=history",{replace:true});
      cache.removeQueries({queryKey:["conversation",url],exact:true});
    } else {
      await request(url+"/title",undefined,"POST",{title:title.trim()});
      setRename(false);
    }
    await Promise.all([cache.invalidateQueries({queryKey:["project",chat.project]}),cache.invalidateQueries({queryKey:["conversations"]})]);
  }});
  return <><DropdownMenu><DropdownMenuTrigger render={<Button size="icon-xs" variant="ghost" aria-label={(chat.title??"新建会话")+"的操作"}/>}><ConsoleIcon name="more"/></DropdownMenuTrigger>
    <DropdownMenuContent><DropdownMenuItem onClick={()=>{setTitle(chat.title??"");setRename(true);}}>重命名</DropdownMenuItem>
      <DropdownMenuItem variant="destructive" disabled={save.isPending} onClick={()=>save.mutate("delete")}>删除</DropdownMenuItem></DropdownMenuContent>
  </DropdownMenu>
  {rename && <Dialog open onOpenChange={v=>{if(!v)setRename(false);}}><DialogContent closeLabel="关闭">
    <DialogTitle>重命名会话</DialogTitle><form className="grid gap-3" onSubmit={event=>{event.preventDefault();if(title.trim())save.mutate("rename");}}>
      <Input aria-label="会话名称" autoFocus maxLength={160} value={title} onChange={event=>setTitle(event.target.value)}/>
      <Button type="submit" disabled={!title.trim()||save.isPending}>保存</Button></form>
  </DialogContent></Dialog>}
  {save.isError && <span role="alert">操作失败，请重试。</span>}</>;
}
