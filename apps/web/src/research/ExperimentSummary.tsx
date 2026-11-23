import {useQuery} from "@tanstack/react-query";
import {useTranslation} from "../i18n";
import {request} from "./workspace-request";

export type ExperimentState="queued"|"running"|"cancelling"|"cancelled"|"failed"|"succeeded";
type Detail={
  experiment_id:string; name:string; state:ExperimentState; result_ref:string|null;
  run:{data_ref:string;period:{decision_from:string;decision_to:string}};
  resolved_signals:Record<string,{definition:{universe_ref:string}}>;
  plan:{task:{kind:string;metrics?:string[];strategy?:{execution:{at:string}}}};
};

export function useExperiment(id:string) {
  return useQuery({queryKey:["experiment",id,"plan"],queryFn:({signal})=>request<Detail>(
    "/api/experiments/"+encodeURIComponent(id)+"?include_plan=true",signal),
    refetchInterval:query=>["queued","running","cancelling"].includes(query.state.data?.state ?? "") ? 2500 : false});
}

export function ExperimentSummary({data}:{data:Detail}) {
  const {t}=useTranslation("projects");
  const universes=[...new Set(Object.values(data.resolved_signals).map(signal=>signal.definition.universe_ref))];
  return <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
    <dt>{t("period")}</dt><dd>{data.run.period.decision_from} – {data.run.period.decision_to}</dd>
    <dt>{t("snapshot")}</dt><dd><code>{data.run.data_ref}</code></dd>
    {universes.length>0 && <><dt>{t("universe")}</dt><dd>{universes.join(", ")}</dd></>}
    {data.plan.task.metrics && <><dt>{t("metrics")}</dt><dd>{data.plan.task.metrics.join(", ")}</dd></>}
    {data.plan.task.strategy && <><dt>{t("execution")}</dt><dd>{data.plan.task.strategy.execution.at}</dd></>}
  </dl>;
}
