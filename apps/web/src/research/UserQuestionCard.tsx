import React from "react";
import { Button } from "../components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card";
import { RadioGroup, RadioGroupItem } from "../components/ui/radio-group";
import { Checkbox } from "../components/ui/checkbox";
import { Textarea } from "../components/ui/textarea";
import {useMutation} from "@tanstack/react-query";
import {useTranslation} from "../i18n";
import {request} from "./workspace-request";

type QuestionOption={id:string;label:string;experiment_id?:string;period?:{decision_from:string;decision_to:string}};
type Answer={option_ids:string[];text:string};
export type UserQuestion={id:number;kind:"question";question:string;question_id:string;target?:string;mode:"approval"|"single_select"|"multi_select"|"free_text";options:QuestionOption[];closed?:boolean;answer:Answer|null};

export function UserQuestionCard({item,url,refresh}:{item:UserQuestion;url:string;refresh:()=>Promise<unknown>}){
  const {t}=useTranslation("chat");
  const [draft,setDraft]=React.useState<Answer>({option_ids:[],text:""});
  const submit=useMutation({mutationFn:(answer:Answer)=>request(url+"/questions/"+encodeURIComponent(item.question_id)+"/answer",undefined,"POST",answer),onSuccess:refresh});
  const value=item.answer??draft,locked=!!item.answer||item.closed||submit.isPending;
  const options=item.options.map(o=>({value:o.id,label:o.period?
    o.label+" · "+o.period.decision_from+" – "+o.period.decision_to+" · "+o.experiment_id:o.label}));
  const ready=item.mode==="free_text"?value.text.trim().length>0:value.option_ids.length>0;
  if(item.mode==="approval")return <Card><CardHeader><CardTitle>操作确认</CardTitle></CardHeader>
    <CardContent className="grid gap-3"><p>{item.question}</p>{item.target && <p>{item.target}</p>}
      {item.answer || item.closed?<p role="status">{item.answer?(item.answer.option_ids[0]==="allow"?"已允许本次操作":"已拒绝本次操作"):"此请求已结束"}</p>:
        <div className="flex gap-2">{item.options.map(option=><Button key={option.id} variant={option.id==="allow"?"default":"outline"}
          disabled={locked} onClick={()=>submit.mutate({option_ids:[option.id],text:""})}>{option.label}</Button>)}</div>}
      {submit.isError && <p role="alert">{t("answerFailed")}</p>}</CardContent></Card>;
  return <Card><CardHeader><CardTitle>{item.question}</CardTitle></CardHeader><CardContent className="grid gap-3">
    {item.mode==="single_select" && <RadioGroup aria-label={item.question} disabled={locked}
      value={value.option_ids[0] ?? ""} onValueChange={id=>setDraft({...value,option_ids:[String(id)]})}>
      {options.map(o=><label key={o.value} className="flex items-center gap-2"><RadioGroupItem value={o.value}/>{o.label}</label>)}
    </RadioGroup>}
    {item.mode==="multi_select" && <div role="group" aria-label={item.question} className="grid gap-2">
      {options.map(o=><label key={o.value} className="flex items-center gap-2"><Checkbox disabled={locked}
        checked={value.option_ids.includes(o.value)} onCheckedChange={checked=>setDraft({...value,
          option_ids:checked?[...value.option_ids,o.value]:value.option_ids.filter(id=>id!==o.value)})}/>{o.label}</label>)}
    </div>}
    <Textarea aria-label={t("answerLabel")} placeholder={t(item.mode==="free_text"?"answerPlaceholder":"answerNote")} maxLength={4096}
      disabled={locked} rows={2} value={value.text} onChange={event=>setDraft({...value,text:event.target.value})}/>
    {item.closed && <p role="status">此问题已结束</p>}
    {!item.answer && !item.closed && <Button className="justify-self-start" disabled={!ready||locked} onClick={()=>submit.mutate(value)}>{t("answer")}</Button>}
    {submit.isError && <p role="alert">{t("answerFailed")}</p>}
  </CardContent></Card>;
}
