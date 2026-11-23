import {useQuery} from "@tanstack/react-query";
import {useTranslation} from "../i18n";
import {request} from "./workspace-request";

export type ExperimentState="queued"|"running"|"cancelling"|"cancelled"|"failed"|"succeeded";
type Detail={
  experiment_id:string; name:string; state:ExperimentState; result_ref:string|null;
  run:{data_ref:string;period:{decision_from:string;decision_to:string};
    initial_state?:{kind:"cash";amount:string;currency:string}|{kind:"snapshot";account_ref:string}};
  derived_from:{kind:"experiment";experiment_id:string;result_ref?:string}|{kind:"forward_result";result_ref:string}|null;
  resolved_signals:Record<string,{definition:{universe_ref:string}}>;
  plan:{task:{kind:string;metrics?:string[];strategy?:{execution:{at:string};policy:{kind:string;k?:number}}}};
};

export function useExperiment(id:string) {
  return useQuery({queryKey:["experiment",id,"plan"],queryFn:({signal})=>request<Detail>(
    "/api/experiments/"+encodeURIComponent(id)+"?include_plan=true",signal),
    refetchInterval:query=>["queued","running","cancelling"].includes(query.state.data?.state ?? "") ? 2500 : false});
}

export function ExperimentSummary({data}:{data:Detail}) {
  const {t}=useTranslation("projects");
  const universes=[...new Set(Object.values(data.resolved_signals).map(signal=>signal.definition.universe_ref))];
  const policy=data.plan.task.strategy?.policy,initial=data.run.initial_state,source=data.derived_from;
  return <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
    <dt>{t("period")}</dt><dd>{data.run.period.decision_from} – {data.run.period.decision_to}</dd>
    <dt>{t("snapshot")}</dt><dd><code>{data.run.data_ref}</code></dd>
    {source?.result_ref && <><dt>{t("sourceReport")}</dt><dd><a href={"/research?"+new URLSearchParams({report:source.result_ref})}>{source.result_ref}</a></dd></>}
    {policy?.kind==="top_k_equal_weight" && <><dt>{t("weighting")}</dt><dd>{t("topEqual")} · {policy.k}</dd></>}
    {initial && <><dt>{t("initialAccount")}</dt><dd>{initial.kind==="cash"?initial.amount+" "+initial.currency:initial.account_ref}</dd></>}
    {universes.length>0 && <><dt>{t("universe")}</dt><dd>{universes.join(", ")}</dd></>}
    {data.plan.task.metrics && <><dt>{t("metrics")}</dt><dd>{data.plan.task.metrics.join(", ")}</dd></>}
    {data.plan.task.strategy && <><dt>{t("execution")}</dt><dd>{data.plan.task.strategy.execution.at}</dd></>}
  </dl>;
}
