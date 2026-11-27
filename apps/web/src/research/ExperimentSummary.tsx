import {useQuery} from "@tanstack/react-query";
import {useTranslation} from "../i18n";
import {request} from "./workspace-request";

export type ExperimentState="queued"|"running"|"cancelling"|"cancelled"|"failed"|"succeeded";
type Policy =
  | {kind:"buy_notional";asset:string;amount:string;currency:string;fee_budget:string}
  | {kind:"top_k_equal_weight";k:number;tie_break:string;fee_budget:string}
  | {kind:"direct_python";universe_ref:string;program:{source:string;runtime_ref:string}}
  | {kind:"framework";universe_ref:string;modules:Record<string,unknown>};
export type ExperimentDetail={
  experiment_id:string; name:string; kind:"factor_evaluation"|"strategy_backtest"; state:ExperimentState; result_ref:string|null;
  folder_id:string; hypothesis:string|null; created_at:string; plan_ref:string;
  progress:{stage:string;completed:number;total:number|null;unit:string};
  error:{code:string;message:string;issues?:{code:string;message:string;path?:string}[]}|null;
  run:{data_ref?:string;period:{decision_from:string;decision_to:string;observe_through:string};
    initial_state?:{kind:"cash";amount:string;currency:string}|{kind:"snapshot";account_ref:string}};
  derived_from:{kind:"experiment";experiment_id:string;result_ref?:string}|{kind:"forward_result";result_ref:string}|null;
  resolved_signals:Record<string,{signal_ref:string;definition:{universe_ref:string;expression:string;decision_at:"after_close";
    neutralization:"none"|"industry";direction:"higher_is_better";missing:"exclude_and_count"}}>;
  plan:{catalog_ref:string;language_version:number;task:{kind:string;metrics?:string[];
    label?:{price:"adjusted_open";entry_offset_sessions:number;holding_sessions:number[]};
    strategy?:{schedule:{rule:"every_session"|"first_session_of_month"}|{every_sessions:number;anchor:"first_decision"};
      execution:{at:"next_open"|"next_close";market_rules_ref:string;cost_model_ref:string};policy:Policy}}};
};

export function useExperiment(id:string) {
  return useQuery({queryKey:["experiment",id,"plan"],queryFn:({signal})=>request<ExperimentDetail>(
    "/api/experiments/"+encodeURIComponent(id)+"?include_plan=true",signal),
    refetchInterval:query=>["queued","running","cancelling"].includes(query.state.data?.state ?? "") ? 2500 : false});
}

export function ExperimentSummary({data}:{data:ExperimentDetail}) {
  const {t}=useTranslation("projects");
  const universes=[...new Set(Object.values(data.resolved_signals).map(signal=>signal.definition.universe_ref))];
  const policy=data.plan.task.strategy?.policy,initial=data.run.initial_state,source=data.derived_from;
  return <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
    <dt>{t("period")}</dt><dd>{data.run.period.decision_from} – {data.run.period.decision_to}</dd>
    <dt>{t("snapshot")}</dt><dd>{data.run.data_ref ? <code>{data.run.data_ref}</code> : t("latestAtExecution")}</dd>
    {source?.result_ref && <><dt>{t("sourceReport")}</dt><dd><a href={"/research?"+new URLSearchParams({report:source.result_ref})}>{source.result_ref}</a></dd></>}
    {policy?.kind==="top_k_equal_weight" && <><dt>{t("weighting")}</dt><dd>{t("topEqual")} · {policy.k}</dd></>}
    {initial && <><dt>{t("initialAccount")}</dt><dd>{initial.kind==="cash"?initial.amount+" "+initial.currency:initial.account_ref}</dd></>}
    {universes.length>0 && <><dt>{t("universe")}</dt><dd>{universes.join(", ")}</dd></>}
    {data.plan.task.metrics && <><dt>{t("metrics")}</dt><dd>{data.plan.task.metrics.join(", ")}</dd></>}
    {data.plan.task.strategy && <><dt>{t("execution")}</dt><dd>{data.plan.task.strategy.execution.at}</dd></>}
  </dl>;
}
