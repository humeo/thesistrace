import {checkpointWhen} from "./pi-documents.mjs";
import {BACKGROUND_CONTEXT as context} from "@earendil-works/chord/context";
import {defineDocFamily,defineSignal} from "@earendil-works/pi-durable";
import {activeSessionActor,originatingInput} from "./chat-authorization.mjs";
import {factorBacktestSource} from "./factor-backtest.mjs";
import {ResearchError} from "./errors.mjs";

export const questionDoc=defineDocFamily({kind:"research.question",version:1,checkpointWhen,scope:"session",family:true,
  initial:()=>({conversation_id:null,answer:null})});
const answered=defineSignal({name:"research.question-answered",version:1,schema:{type:"string"}});
const invalid=message=>new ResearchError("INVALID_INPUT",message);

async function optionsFor(workspace,args,sessionId){
  const options=[];
  const seen=new Set();
  const input=args.options??[];
  if(args.selection_mode==="free_text" ? input.length>0 : input.length<2)throw invalid("Choose the option count for this question mode");
  const actor=input.some(o=>o.result_ref) && await activeSessionActor(workspace,sessionId);
  for(const option of input){
    let item;
    if(option.result_ref){
      if(args.selection_mode!=="single_select")throw invalid("Select one source report at a time");
      const source=await factorBacktestSource(workspace.env,actor,option.result_ref,option.experiment_id);
      item={id:source.result_ref,label:source.name??source.experiment_id,experiment_id:source.experiment_id,
        result_ref:source.result_ref,period:source.run.period};
    }else item={id:option.id,label:option.label};
    if(seen.has(item.id))throw invalid("Options must have distinct IDs");
    seen.add(item.id);
    options.push(item);
  }
  return options;
}

export function askUserTool(workspace){
  const id={type:"string",minLength:1,maxLength:128};
  const options={type:"array",maxItems:8,items:{oneOf:[
    {type:"object",properties:{id,label:{type:"string",minLength:1,maxLength:250}},required:["id","label"],additionalProperties:false},
    {type:"object",properties:{experiment_id:id,result_ref:id},required:["experiment_id","result_ref"],additionalProperties:false}
  ]}};
  return {name:"ask_user",description:"Ask the researcher a question and wait for the answer to this tool. Use free_text, single_select or multi_select. For a choice between factor reports, supply real experiment_id and result_ref pairs from the research records.",
    parameters:{type:"object",properties:{question:{type:"string",minLength:1,maxLength:500},
      selection_mode:{type:"string",enum:["free_text","single_select","multi_select"]},options},
      required:["question","selection_mode"],additionalProperties:false},
    replay:"safe",async execute(args,api,ctx){
      const {session_id}=await originatingInput(workspace,api,ctx);
      const wait=await requestAnswer(api,ctx,async()=>({question:args.question,mode:args.selection_mode,
        options:await optionsFor(workspace,args,session_id)}));
      if(wait.sleep)return wait;
      if(wait.state.source)await activeSessionActor(workspace,session_id);
      return {output:[{type:"text",text:JSON.stringify({question_id:wait.qid,...wait.state.answer,...(wait.state.source && {source:wait.state.source})})}]};
    }};
}

// Pi keeps the original tool task asleep. Replaying it consumes only the signal addressed to this request.
async function requestAnswer(api,ctx,describe){
  const qid=await api.memo("question_id",crypto.randomUUID(),ctx);
  const signal=await api.readSignal(answered,"answer",ctx);
  const state=await api.snapshot(questionDoc,qid,ctx);
  if(signal && "value" in signal){
    if(signal.value!==qid || !state?.answer)throw new ResearchError("STATE_CONFLICT","Question answer could not be verified");
    return {state,qid};
  }
  if(!state?.conversation_id){
    const info=await describe();
    await api.commit(async tx=>{
      const current=await tx.doc(questionDoc,qid,null);
      if(current.conversation_id)return;
      Object.assign(current,{conversation_id:api.conversationId,task_id:api.taskId,...info});
      await tx.appendEntry(api.conversationId,{kind:"research.question",data:{question_id:qid}});
    },ctx);
  }
  return {sleep:{signals:[answered.key("answer")]}};
}

const changes={run_experiment:"提交历史实验",submit_research_batch:"提交批量研究",cancel_experiment:"取消实验",
  cancel_research_batch:"取消批量研究",start_forward_test:"创建每日追踪",refresh_forward_test:"更新每日追踪",stop_forward_test:"停止每日追踪"};

export async function reviewOperation(name,args,api,ctx){
  const decision=await requestAnswer(api,ctx,async()=>{
    const target=args.id ?? args.forward_test_id ?? args.name ?? args.plan?.plan_ref ?? args.data_source_ref ?? args.scope?.universe_ref;
    const period=args.run?.period ?? args.scope?.period;
    const affected=[target,period && (period.decision_from+" 至 "+period.decision_to),
      args.items && args.items.length+" 项实验",args.selected_ids?.join("、")].filter(Boolean).join(" · ");
    return {mode:"approval",question:changes[name],target:affected,options:[{id:"allow",label:"允许本次"},{id:"deny",label:"拒绝"}]};
  });
  if(decision.sleep){
    await api.details({waiting_for:"approval"},ctx);
    return decision;
  }
  if(decision.state.answer.option_ids[0]==="deny"){
    return {output:[{type:"text",text:JSON.stringify({decision:"denied",operation:name})}],isError:true};
  }
  return null;
}

function normalizeAnswer(state,input){
  const ids=input.option_ids??[],text=input.text?.trim()??"";
  if(state.mode==="approval" && (text || ids.length!==1))throw invalid("Choose one decision for this operation");
  if(state.mode==="free_text"){
    if(!text || ids.length)throw invalid("Enter an answer to this question");
  }else if(!ids.length || (state.mode==="single_select" && ids.length!==1) ||
           new Set(ids).size!==ids.length || ids.some(id=>!state.options.some(o=>o.id===id))){
    throw invalid("Choose from the offered options");
  }
  return {option_ids:state.options.filter(o=>ids.includes(o.id)).map(o=>o.id),text};
}

export async function answerQuestion(workspace,project,conversation,id,input,sessionId){
  const chat=await workspace.conversations.find(project,conversation);
  const state=await workspace.harness.snapshot(questionDoc,id,context);
  if(state?.conversation_id!==chat.id)throw new ResearchError("NOT_FOUND","Question was not found");
  const answer=normalizeAnswer(state,input);
  const receipt={question_id:id,answer};
  function replay(saved){
    if(JSON.stringify(saved.option_ids)!==JSON.stringify(answer.option_ids) || saved.text!==answer.text)
      throw new ResearchError("STATE_CONFLICT","A different answer was already submitted");
    return receipt;
  }
  if(state.answer)return replay(state.answer);
  const selected=state.options.find(o=>o.result_ref && o.id===answer.option_ids[0]);
  const source=selected && await factorBacktestSource(workspace.env,await activeSessionActor(workspace,sessionId),selected.result_ref,selected.experiment_id);
  await workspace.arm();
  const result=await chat.commit(async tx=>{
    const current=await tx.doc(questionDoc,id,null);
    if(current.answer)return replay(current.answer);
    const signal=await tx.signal(state.task_id,answered,"answer",id);
    if(signal!=="delivered")throw new ResearchError("STATE_CONFLICT","The original question is no longer pending");
    current.answer=answer;
    if(source){
      current.source=source;
      await workspace.conversations.recordExperiment(tx,project,source);
      await tx.appendEntry(chat.id,{kind:"research.factor-backtest",data:source});
    }
    return receipt;
  },context);
  workspace.harness.resume();
  workspace.state.waitUntil(chat.waitForIdle(context));
  return result;
}
