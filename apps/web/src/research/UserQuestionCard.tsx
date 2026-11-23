import React from "react";
import {Button,Card,Checkbox,Flex,Input,Radio} from "antd";
import {useMutation} from "@tanstack/react-query";
import {useTranslation} from "../i18n";
import {request} from "./workspace-request";

type QuestionOption={id:string;label:string;experiment_id?:string;period?:{decision_from:string;decision_to:string}};
type Answer={option_ids:string[];text:string};
export type UserQuestion={id:number;kind:"question";question:string;question_id:string;mode:"single_select"|"multi_select"|"free_text";options:QuestionOption[];answer:Answer|null};

export function UserQuestionCard({item,url,refresh}:{item:UserQuestion;url:string;refresh:()=>Promise<unknown>}){
  const {t}=useTranslation("chat");
  const [draft,setDraft]=React.useState<Answer>({option_ids:[],text:""});
  const submit=useMutation({mutationFn:(answer:Answer)=>request(url+"/questions/"+encodeURIComponent(item.question_id)+"/answer",undefined,"POST",answer),onSuccess:refresh});
  const value=item.answer??draft,locked=!!item.answer||submit.isPending;
  const options=item.options.map(o=>({value:o.id,label:o.period?
    o.label+" · "+o.period.decision_from+" – "+o.period.decision_to+" · "+o.experiment_id:o.label}));
  const ready=item.mode==="free_text"?value.text.trim().length>0:value.option_ids.length>0;
  return <Card title={item.question} size="small"><Flex vertical gap={10}>
    {item.mode==="single_select" && <Radio.Group aria-label={item.question} disabled={locked}
      value={value.option_ids[0]} options={options} onChange={event=>setDraft({...value,option_ids:[event.target.value]})}/>}
    {item.mode==="multi_select" && <Checkbox.Group aria-label={item.question} disabled={locked}
      value={value.option_ids} options={options} onChange={ids=>setDraft({...value,option_ids:ids.map(String)})}/>}
    <Input.TextArea aria-label={t("answerLabel")} placeholder={t(item.mode==="free_text"?"answerPlaceholder":"answerNote")} maxLength={4096}
      disabled={locked} autoSize={{minRows:1,maxRows:4}} value={value.text} onChange={event=>setDraft({...value,text:event.target.value})}/>
    {!item.answer && <Button disabled={!ready||locked} onClick={()=>submit.mutate(value)}>{t("answer")}</Button>}
    {submit.isError && <p role="alert">{t("answerFailed")}</p>}
  </Flex></Card>;
}
