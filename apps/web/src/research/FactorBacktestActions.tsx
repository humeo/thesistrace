import React from "react";
import {useMutation} from "@tanstack/react-query";
import {Button} from "../components/ui/button";
import {Input} from "../components/ui/input";
import {useTranslation} from "../i18n";
import {request} from "./workspace-request";

type Project={id:string;title:string};
const projects="/api/workspace/projects";

export function PrepareFactorBacktest({resultRef,threadUrl,onPrepared}:{resultRef:string;threadUrl?:string;onPrepared?:()=>Promise<unknown>}){
  const {t}=useTranslation("projects");
  const [choices,setChoices]=React.useState<Project[]|null>(null);
  const [name,setName]=React.useState("");
  const key=React.useRef(crypto.randomUUID());
  const created=React.useRef<Project|null>(null);
  const prepare=useMutation({mutationFn:async(project?:Project)=>{
    if(!threadUrl && !project){
      const {items}=await request<{items:Project[]}>(projects);
      if(items.length!==1){setChoices(items);return;}
      project=items[0];
    }
    const path=threadUrl??projects+"/"+encodeURIComponent(project!.id);
    const reply=await request<{id:string}>(path+"/factor-backtests",undefined,"POST",{result_ref:resultRef,request_id:key.current});
    if(threadUrl){await onPrepared?.();return;}
    window.location.assign("/workspace?"+new URLSearchParams({project:project!.id,chat:reply.id}));
  }});
  const create=useMutation({mutationFn:async()=>{
    created.current??=await request<Project>(projects,undefined,"POST",{title:name.trim()});
    await prepare.mutateAsync(created.current);
  }});
  const busy=prepare.isPending||create.isPending;
  return <div className="space-y-2">
    <Button type="button" size="sm" variant="outline" disabled={busy} onClick={()=>prepare.mutate(undefined)}>{t("factorBacktest")}</Button>
    {choices && <div className="space-y-2"><p>{t("backtestProject")}</p>
      {choices.map(p=><Button key={p.id} type="button" variant="ghost" disabled={busy} onClick={()=>prepare.mutate(p)}>{p.title}</Button>)}
      {!choices.length && <form onSubmit={e=>{e.preventDefault();if(name.trim())create.mutate();}}>
        <Input aria-label={t("title")} value={name} onChange={e=>setName(e.target.value)} maxLength={160}/>
        <Button disabled={busy||!name.trim()} size="sm" type="submit">{t("create")}</Button></form>}
    </div>}
    {(prepare.isError||create.isError) && <p role="alert">{t("error")}</p>}
  </div>;
}

export type FactorOption={experiment_id:string;result_ref:string;name:string|null;period:{decision_from:string;decision_to:string}};
export type FactorQuestion={id:number;kind:"question";question:string;question_id:string;options:FactorOption[];selected:string|null};
export function FactorQuestionCard({item,url,refresh}:{item:FactorQuestion;url:string;refresh:()=>Promise<unknown>}){
  const {t}=useTranslation("projects");
  const answer=useMutation({mutationFn:(result_ref:string)=>request(url+"/questions/"+encodeURIComponent(item.question_id)+"/answer",undefined,"POST",{result_ref}),onSuccess:refresh});
  return <fieldset className="space-y-2" disabled={!!item.selected||answer.isPending}>
    <legend>{item.question}</legend>
    {item.options.map(o=><Button key={o.result_ref} type="button" variant={o.result_ref===item.selected?"default":"outline"} onClick={()=>answer.mutate(o.result_ref)}>
      {o.name||o.experiment_id} · {o.period.decision_from} – {o.period.decision_to} · {o.experiment_id}</Button>)}
    {answer.isError && <p role="alert">{t("error")}</p>}
  </fieldset>;
}
