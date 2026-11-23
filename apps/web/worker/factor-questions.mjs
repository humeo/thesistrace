import {BACKGROUND_CONTEXT as context} from "@earendil-works/chord/context";
import {defineDoc,defineDocFamily} from "@earendil-works/pi-durable";
import {factorBacktestSource} from "./factor-backtest.mjs";
import {ResearchError} from "./errors.mjs";

export const questionDoc=defineDocFamily({kind:"research.factor-question",version:1,scope:"session",family:true,
  initial:()=>({conversation_id:null,selected:null,delivered:false})});
const outgoing=defineDoc({kind:"research.question-answers",version:1,scope:"session",initial:()=>({ids:[]})});

async function owner(workspace){
  const id=await workspace.state.storage.get("researcher");
  const subject=await workspace.env.DB.prepare("SELECT workos_subject FROM researchers WHERE id=?").bind(id).first("workos_subject");
  if(!subject)throw new ResearchError("FORBIDDEN","Researcher access is unavailable");
  return {subject,owner:true,source:"chat"};
}

export function askFactorQuestion(workspace){
  const id={type:"string",minLength:1,maxLength:128};
  return {name:"ask_user",description:"Ask the researcher to choose among real factor experiments previously found by list_experiments. Send each record's experiment_id and result_ref. Wait for the answer before preparing a backtest.",
    parameters:{type:"object",properties:{question:{type:"string",minLength:1,maxLength:500},
      candidates:{type:"array",minItems:2,maxItems:8,items:{type:"object",properties:{experiment_id:id,result_ref:id},
        required:["experiment_id","result_ref"],additionalProperties:false}}},required:["question","candidates"],additionalProperties:false},
    replay:"safe",async execute(args,api,ctx){
      const qid=await api.memo("question_id",crypto.randomUUID(),ctx);
      const actor=await owner(workspace);
      const options=[];
      const seen=new Set();
      for(const {experiment_id,result_ref} of args.candidates){
        if(seen.has(result_ref))throw new ResearchError("INVALID_INPUT","Candidates must be distinct");
        seen.add(result_ref);
        const item=await factorBacktestSource(workspace.env,actor,result_ref,experiment_id);
        options.push({experiment_id,result_ref,name:item.name,period:item.run.period});
      }
      await api.commit(async tx=>{
        const state=await tx.doc(questionDoc,qid,null);
        if(state.conversation_id)return;
        Object.assign(state,{conversation_id:api.conversationId,question:args.question,options});
        await tx.appendEntry(api.conversationId,{kind:"research.question",data:{question_id:qid}});
      },ctx);
      return {output:[{type:"text",text:"Waiting for the researcher's selection."}],control:{terminate:true}};
    }};
}

async function deliver(workspace,id){
  const state=await workspace.harness.snapshot(questionDoc,id,context);
  if(!state?.selected)throw new ResearchError("STATE_CONFLICT","Question has no answer");
  const chat=await workspace.harness.conversation(state.conversation_id,context);
  const request_id="answer."+id;
  const submission=await chat.submit({type:"input",requestId:request_id,whenBusy:"followUp",
    content:"我选择了这个因子报告。"+JSON.stringify(state.source),
    entry:{kind:"research.answer",data:{question_id:id,request_id,project_id:state.project_id,source:state.source}}},context);
  await chat.commit(async tx=>{
    (await tx.doc(questionDoc,id,null)).delivered=true;
    const queue=await tx.doc(outgoing);
    queue.ids=queue.ids.filter(current=>current!==id);
  },context);
  workspace.state.waitUntil(chat.waitForIdle(context));
  return {submission_id:submission.id};
}

export async function deliverAnswers(workspace){
  const queue=await workspace.harness.snapshot(outgoing,context);
  for(const id of queue?.ids??[])await deliver(workspace,id);
}

export async function answerFactorQuestion(workspace,project,conversation,id,resultRef){
  const chat=await workspace.conversations.find(project,conversation);
  const state=await workspace.harness.snapshot(questionDoc,id,context);
  if(state?.conversation_id!==chat.id)throw new ResearchError("NOT_FOUND","Question was not found");
  const chosen=state.options.find(item=>item.result_ref===resultRef);
  if(!chosen)throw new ResearchError("INVALID_INPUT","Choose one of the offered reports","/result_ref");
  if(state.selected && state.selected!==resultRef)throw new ResearchError("STATE_CONFLICT","A different choice was already submitted");
  if(state.delivered){
    const previous=await chat.commit(tx=>tx.submissionByRequest(chat.id,"answer."+id),context);
    return {submission_id:previous.id};
  }
  const source=await factorBacktestSource(workspace.env,await owner(workspace),chosen.result_ref,chosen.experiment_id);
  await workspace.arm();
  await chat.commit(async tx=>{
    const current=await tx.doc(questionDoc,id,null);
    if(current.selected && current.selected!==resultRef)throw new ResearchError("STATE_CONFLICT","A different choice was already submitted");
    if(current.selected)return;
    Object.assign(current,{selected:resultRef,source,project_id:project});
    (await tx.doc(outgoing)).ids.push(id);
    await workspace.conversations.recordExperiment(tx,project,source);
  },context);
  return deliver(workspace,id);
}
