import {fauxAssistantMessage,fauxToolCall} from "@earendil-works/pi-ai/providers/faux";

const tool=(name,args)=>fauxAssistantMessage(fauxToolCall(name,args),{stopReason:"toolUse"});
const textOf=m=>typeof m.content==="string"?m.content:m.content.filter(p=>p.type==="text").map(p=>p.text).join("");
const dataOf=m=>{try{return JSON.parse(textOf(m));}catch{return null;}};

// Deterministic provider for the conditional-research acceptance case. All decisions use Pi's model transcript.
export async function followUpModel(transcript,gate,observe){
  const messages=transcript.messages;
  const index=messages.findLastIndex(m=>m.role==="user" && dataOf(m)?.type==="experiment.finished");
  if(index<0)return fauxAssistantMessage("No completion input");
  const event=dataOf(messages[index]);
  if(event.state!=="succeeded" || event.research_kind!=="factor_evaluation")
    return fauxAssistantMessage("已收到策略或取消结果。");
  const results=messages.slice(index+1).filter(m=>m.role==="toolResult");
  if(!results.length)return tool("read_result",{result_ref:event.result_ref,table:"factor_summary"});
  const last=results.at(-1),data=dataOf(last);
  observe({event:event.event_id,tool:last.toolName,code:data?.error?.code??null});
  if(last.isError)return fauxAssistantMessage(data?.error?.code??"Tool failed");
  if(last.toolName==="read_result"){
    const row=data.rows.find(({values:v})=>v.metric_id==="mean_daily_rank_ic" && v.horizon_sessions===5);
    if(!row || row.values.value===null)return fauxAssistantMessage("没有有效五日指标。");
    const decision=messages.slice(0,index).filter(m=>m.role==="user").map(textOf)
      .findLast(text=>text==="先测五日 Rank IC，大于零再回测。" || text==="只看指标，取消后续回测。");
    if(!decision)return fauxAssistantMessage("缺少发起指令。");
    if(decision==="只看指标，取消后续回测。")return fauxAssistantMessage("按最新要求，只看指标。");
    if(!(row.values.value>0))return fauxAssistantMessage("五日 Rank IC 没有大于零。");
    return tool("get_experiment",{id:event.experiment_id,include_plan:true});
  }
  if(last.toolName==="get_experiment"){
    if(gate){gate.ready=true;await gate.promise;}
    const score={signal_ref:data.signals.subject};
    const strategy={schedule:{at:"after_close",every_sessions:10,anchor:"first_decision"},
      policy:{kind:"top_k_equal_weight",score,k:10,tie_break:"asset_id",fee_budget:"within_target"},
      execution:{at:"next_open",market_rules_ref:"cn_a_daily_lots_v1",cost_model_ref:"cn_a_commission_3bp_v1"}};
    const {decision_from,decision_to}=data.run.period;
    return tool("run_experiment",{plan:{language_version:1,catalog_ref:data.plan.catalog_ref,task:{kind:"strategy_backtest",strategy}},
      run:{data_ref:data.run.data_ref,period:{decision_from,decision_to},initial_state:{kind:"cash",currency:"CNY",amount:"1000000.00"}},
      derived_from:{kind:"experiment",experiment_id:event.experiment_id,result_ref:event.result_ref}});
  }
  return fauxAssistantMessage("Unknown research step");
}
