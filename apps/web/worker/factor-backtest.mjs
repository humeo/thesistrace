import {ResearchError} from "./errors.mjs";
import {getExperiment} from "./experiments.mjs";
import {readResult} from "./reports.mjs";

export async function factorBacktestSource(env,actor,result_ref,expected){
  const report=await readResult(env,actor,{result_ref});
  if(report.kind!=="factor_evaluation" || report.owner.kind!=="experiment")
    throw new ResearchError("INVALID_INPUT","Choose a published factor evaluation","/result_ref");
  const experiment_id=report.owner.experiment_id;
  if(expected && expected!==experiment_id)
    throw new ResearchError("NOT_FOUND","Selected experiment and report differ");
  const detail=await getExperiment(env,actor,{id:experiment_id,include_plan:true});
  if(detail.plan_ref!==report.plan_ref || !detail.signals.subject)
    throw new ResearchError("TEMPORARILY_UNAVAILABLE","Source report and frozen signal differ");
  const {decision_from,decision_to}=detail.run.period;
  return {experiment_id,result_ref,name:detail.name,signal_ref:detail.signals.subject,catalog_ref:detail.plan.catalog_ref,
    run:{data_ref:report.data_ref,period:{decision_from,decision_to}},
    derived_from:{kind:"experiment",experiment_id,result_ref}};
}

export function factorSourceEntry(source){
  return {kind:"research.factor-backtest",data:source,model:[{
    role:"user",timestamp:Date.now(),
    content:"为这份因子报告准备独立策略回测。所选信号、来源和可编辑的运行默认值为 "+JSON.stringify(source)+
      "。等我给出策略或确认运行后，再调用研究工具。"}]};
}
