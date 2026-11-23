import type {ReactNode} from "react";
import {Card,CardContent,CardHeader,CardTitle} from "../components/ui/card";
import {Collapsible,CollapsibleContent,CollapsibleTrigger} from "../components/ui/collapsible";
import {Button} from "../components/ui/button";
import {useQuery} from "@tanstack/react-query";
import {useTranslation} from "../i18n";
import {request,RequestFailure} from "./workspace-request";

const reasons={
  OPEN_TIME_UNVERIFIABLE:"openingUnverified",
  SNAPSHOT_INVALID:"snapshotInvalid",FACTOR_DATA_INVALID:"factorDataInvalid",INSUFFICIENT_WARMUP:"insufficientWarmup",
  RESOURCE_EXHAUSTED:"resourceExhausted",CALCULATION_ARITHMETIC:"arithmetic",CALCULATION_FAILED:"calculationFailed",
} as const;
type MemberState="queued"|"running"|"cancelling"|"succeeded"|"failed"|"cancelled";
type Failure={code:string;issues?:{code:string}[]};
function failureKey(error:Failure) {
  const code=error.issues?.[0]?.code;
  return code && Object.hasOwn(reasons,code)?reasons[code as keyof typeof reasons]:"calculationFailed";
}
type Member={item_key:string;experiment_id:string;state:MemberState;result_ref:string|null;error:Failure|null};
type Batch={batch_id:string;state:string;progress:{completed:number;total:number};items:Member[]};

export function BatchContents({id,disclosure}:{id:string;disclosure:(label:string,children:ReactNode)=>ReactNode}){
  const {t}=useTranslation("projects");
  const query=useQuery({queryKey:["research-batch",id],queryFn:({signal})=>request<Batch>("/api/research-batches/"+encodeURIComponent(id),signal),
    refetchInterval:q=>q.state.data && ["queued","running","cancelling"].includes(q.state.data.state)?2000:false});
  const batch=query.data;
  if(query.isError)return query.error instanceof RequestFailure && [403,404].includes(query.error.status) ?
    <p role="status">{t("inaccessible")}</p> : <p role="alert">{t("error")}</p>;
  if(!batch)return <p role="status">{t("loading")}</p>;
  return <div className="space-y-2"><code>{id}</code>
    <p role="status">{t("batchProgress",{done:batch.progress.completed,total:batch.progress.total})}</p>
    {disclosure(t("batchMembers"),<ul>{batch.items.map(item=><li key={item.item_key}>
      <a href={item.result_ref?"/research?"+new URLSearchParams({report:item.result_ref}):"/research?"+new URLSearchParams({experiment:item.experiment_id})}>{item.item_key}</a>
      {" · "}{t(`experimentState.${item.state}`)}
      {item.error && <> · {t(`batchFailure.${failureKey(item.error)}`)}</>}
    </li>)}</ul>)}
  </div>;
}

export function ResearchBatchCard({id}:{id:string}){
  const {t}=useTranslation("projects");
  return <Card><CardHeader><CardTitle>{t("researchBatch")}</CardTitle></CardHeader><CardContent>
    <BatchContents id={id} disclosure={(label,children)=><Collapsible>
      <CollapsibleTrigger render={<Button variant="outline" size="sm"/>}>{label}</CollapsibleTrigger>
      <CollapsibleContent className="py-2">{children}</CollapsibleContent>
    </Collapsible>}/>
  </CardContent></Card>;
}
