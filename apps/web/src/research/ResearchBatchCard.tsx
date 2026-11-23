import {Card,Collapse,Flex,Typography} from "antd";
import {useQuery} from "@tanstack/react-query";
import {useTranslation} from "../i18n";
import {request} from "./workspace-request";

type Member={item_key:string;experiment_id:string;state:string;result_ref:string|null;error:{code:string;message:string}|null};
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
      {" · "}{t(("experimentState."+item.state) as "experimentState.running")}
      {item.error && <> · {item.error.message}</>}
    </li>)}</ul>}]}/>
  </Flex></Card>;
}
