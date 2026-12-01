import { ConsoleIcon } from "./ConsoleIcon";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { Button, buttonVariants } from "../components/ui/button";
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
  return <section className="console-project"><h1>项目指令</h1>
    <form className="console-project-instructions" onSubmit={e=>{e.preventDefault();if(!save.isPending)save.mutate();}}>
      <label htmlFor="project-instructions">共同指令</label><p>本项目里的所有会话都会使用这些指令。</p>
      <Textarea id="project-instructions" autoFocus value={text} onChange={event=>setText(event.target.value)} maxLength={16000} rows={7}/>
      <p>保存后，从下一次模型请求起生效。</p>
      {save.isError && <p role="alert">保存失败，请重试。</p>}
      <div className="flex justify-end gap-2"><Button variant="ghost" size="sm" disabled={save.isPending} onClick={close}>取消</Button>
        <Button size="sm" type="submit" disabled={save.isPending}>保存指令</Button></div>
    </form></section>;
}

export function ProjectOverview({ id, attach }: { id:string; attach:string }) {
  const [params]=useSearchParams();
  const navigate=useNavigate();
  const query = useQuery({queryKey:["project",id],queryFn:({signal})=>request<ProjectRecord>(projectApi(id),signal)});
  const project = query.data;
  if (query.isError) return <div className="console-page"><p role="alert">无法打开项目。</p><Button onClick={()=>void query.refetch()}>重试</Button></div>;
  if (!project) return <p className="console-page" role="status">正在打开项目…</p>;
  const link=chatLink(id,undefined,attach);
  if(params.get("view")==="instructions")return <Instructions project={project} close={()=>navigate(link)}/>;
  const newChat = chatLink(id, undefined, attach) + "&new=1";
  const createLink = <Link to={newChat} className={buttonVariants({size:"sm"})}><ConsoleIcon name="square-pen" />新建会话</Link>;
  return <section className="console-project">
    <div className="console-project-heading"><h1><ConsoleIcon name="folder" />{project.title}</h1>
      <Link className={buttonVariants({variant:"ghost",size:"sm"})} to={link+"&view=instructions"}><ConsoleIcon name="document" />项目指令</Link></div>
    {project.conversations.length ? <><div className="console-project-heading"><h2>项目会话</h2>{createLink}</div>
      <ConversationList label="项目会话" attach={attach} items={project.conversations.map(chat=>({...chat,project:id})).sort((a,b)=>b.updated_at-a.updated_at)}/></> : <div className="console-project-empty"><h2>还没有会话</h2>
      <p>在这里新建的会话都会保存在「{project.title}」中。</p>{createLink}</div>}
    {!!project.reports.length && <section className="grid gap-3"><h2>项目研究报告</h2>
      {project.reports.map(r=><Link key={r.experiment_id} to={"/research?" + new URLSearchParams(r.result_ref ? {report:r.result_ref} : {experiment:r.experiment_id})}>{r.experiment_id}</Link>)}
    </section>}
  </section>;
}
