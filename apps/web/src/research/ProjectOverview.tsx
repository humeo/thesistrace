import { FileText, Folder, NotePencil } from "@phosphor-icons/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router";
import { Button, buttonVariants } from "../components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "../components/ui/dialog";
import { ConversationList } from "./ConversationList";
import { Textarea } from "../components/ui/textarea";
import { chatLink, projectApi, type ProjectRecord } from "./console-navigation";
import { request } from "./workspace-request";

function Instructions({ project, close }: { project: ProjectRecord; close: () => void }) {
  const [text, setText] = useState(project.instructions);
  const cache = useQueryClient();
  const save = useMutation({
    mutationFn: () => request<ProjectRecord>(projectApi(project.id) + "/instructions", undefined, "POST", {instructions:text.trim()}),
    onSuccess: data => {cache.setQueryData(["project", project.id], data);close();},
  });
  return <Dialog open onOpenChange={v=>{if(!v)close();}}><DialogContent closeLabel="关闭"><DialogTitle>项目指令</DialogTitle>
    <Textarea aria-label="项目指令" placeholder="这个项目里的会话应遵循哪些要求？" autoFocus value={text}
      onChange={event=>setText(event.target.value)} maxLength={16000} rows={7}/>
    {save.isError && <p role="alert">保存失败，请重试。</p>}
    <Button className="justify-self-end" disabled={save.isPending} onClick={()=>save.mutate()}>保存</Button>
  </DialogContent></Dialog>;
}

export function ProjectOverview({ id, attach }: { id:string; attach:string }) {
  const [edit,setEdit] = useState(false);
  const query = useQuery({queryKey:["project",id],queryFn:({signal})=>request<ProjectRecord>(projectApi(id),signal)});
  const project = query.data;
  if (query.isError) return <div className="console-page"><p role="alert">无法打开项目。</p><Button onClick={()=>void query.refetch()}>重试</Button></div>;
  if (!project) return <p className="console-page" role="status">正在打开项目…</p>;
  const newChat = chatLink(id, undefined, attach) + "&new=1";
  return <section className="console-project">
    <div className="console-project-heading"><h1><Folder />{project.title}</h1>
      <Button variant="ghost" size="sm" onClick={()=>setEdit(true)}><FileText />项目指令</Button></div>
    <div className="console-project-heading"><h2>项目会话</h2><Link to={newChat} className={buttonVariants({})}><NotePencil />新建会话</Link></div>
    {project.conversations.length ? <ConversationList label="项目会话" attach={attach} items={project.conversations.map(chat=>({...chat,project:id})).sort((a,b)=>b.updated_at-a.updated_at)}/> : <p className="text-muted-foreground">这个项目还没有会话。</p>}
    {!!project.reports.length && <section className="grid gap-3"><h2>项目研究报告</h2>
      {project.reports.map(r=><Link key={r.experiment_id} to={"/research?" + new URLSearchParams(r.result_ref ? {report:r.result_ref} : {experiment:r.experiment_id})}>{r.experiment_id}</Link>)}
    </section>}
    {edit && <Instructions project={project} close={()=>setEdit(false)}/>}
  </section>;
}
