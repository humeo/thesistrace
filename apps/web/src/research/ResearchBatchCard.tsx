import {Card,Collapse,Flex,Typography} from "antd";
import {useQuery} from "@tanstack/react-query";
import {useTranslation} from "../i18n";
import {request} from "./workspace-request";

const reasons={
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

export function ResearchBatchCard({id}:{id:string}){
  const {t}=useTranslation("projects");
  const query=useQuery({queryKey:["research-batch",id],queryFn:({signal})=>request<Batch>("/api/research-batches/"+encodeURIComponent(id),signal),
    refetchInterval:q=>q.state.data && ["queued","running","cancelling"].includes(q.state.data.state)?2000:false});
  const batch=query.data;
  if(query.isError)return <p role="alert">{t("error")}</p>;
  if(!batch)return <p role="status">{t("loading")}</p>;
  return <Card size="small" title={t("researchBatch")}><Flex vertical gap={6}>
    <Typography.Text code>{id}</Typography.Text>
    <p role="status">{t("batchProgress",{done:batch.progress.completed,total:batch.progress.total})}</p>
    <Collapse size="small" items={[{key:"members",label:t("batchMembers"),children:<ul>{batch.items.map(item=><li key={item.item_key}>
      <a href={item.result_ref?"/research?"+new URLSearchParams({report:item.result_ref}):"/research?"+new URLSearchParams({experiment:item.experiment_id})}>{item.item_key}</a>
      {" · "}{t(`experimentState.${item.state}`)}
      {item.error && <> · {t(`batchFailure.${failureKey(item.error)}`)}</>}
    </li>)}</ul>}]}/>
  </Flex></Card>;
}
