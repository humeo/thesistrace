import {useState} from "react";
import {useInfiniteQuery,useMutation,useQuery,useQueryClient} from "@tanstack/react-query";
import {Button} from "../components/ui/button";
import {useTranslation} from "../i18n";
import {request} from "./workspace-request";

type Track={forward_test_id:string;state:string;first_session:string;decision_through:string|null;result_ref:string|null};
type Detail=Track & {initial_state:{amount:string;currency:string};blocked_reason:{message:string;missing_input?:{session:string;catalog_id:string}}|null;last_advance:{state:string}|null};
type Publication={result_ref:string;decision_through:string;published_at:string};
type Page<T>={items:T[];next_cursor:string|null};
const base="/api/forward-tests";
const report=(ref:string)=>"/research?"+new URLSearchParams({report:ref});

function TrackDetail({id}:{id:string}){
  const {t}=useTranslation("projects");
  const cache=useQueryClient(),path=base+"/"+encodeURIComponent(id);
  const detail=useQuery({queryKey:["forward",id],queryFn:({signal})=>request<Detail>(path,signal),
    refetchInterval:q=>["queued","running","stopping"].includes(q.state.data?.last_advance?.state??"")?2500:false});
  const versions=useInfiniteQuery({queryKey:["forward-versions",id,detail.data?.result_ref],initialPageParam:"",
    queryFn:({signal,pageParam})=>request<Page<Publication>>(path+"?view=publications"+(pageParam?"&cursor="+encodeURIComponent(pageParam):""),signal),
    getNextPageParam:page=>page.next_cursor??undefined});
  const [pending,setPending]=useState<{action:string;key:string}|null>(null);
  const action=useMutation({mutationFn:({action,key}:{action:string;key:string})=>request(path+"/"+action,undefined,"POST",{request_id:key}),
    onSuccess:async()=>{setPending(null);await Promise.all([cache.invalidateQueries({queryKey:["forward",id]}),cache.invalidateQueries({queryKey:["forward-list"]})]);}});
  function submit(name:string){
    const cmd=pending?.action===name?pending:{action:name,key:crypto.randomUUID()};
    setPending(cmd);action.mutate(cmd);
  }
  if(detail.isError)return <p role="alert">{t("recordError")}</p>;
  if(!detail.data)return <p role="status">{t("loading")}</p>;
  const row=detail.data,missing=row.blocked_reason?.missing_input;
  return <section className="space-y-4"><a href="/daily-tracks">{t("tracking")}</a>
    <h1 className="text-xl">{t("trackFrom")} {row.first_session}</h1>
    <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm"><dt>{t("initialAccount")}</dt><dd>{row.initial_state.amount} {row.initial_state.currency} · {t("emptyStartingHoldings")}</dd>
      <dt>{t("trackThrough")}</dt><dd>{row.decision_through??"—"}</dd></dl>
    <p role="status">{missing?t("trackingMissing",{day:missing.session,field:missing.catalog_id}):row.blocked_reason?.message??t(("trackState."+row.state) as "trackState.active")}</p>
    {["active","blocked"].includes(row.state) && <div className="flex gap-2">
      <Button disabled={action.isPending} onClick={()=>submit("refresh")}>{t("refreshTracking")}</Button>
      <Button variant="outline" disabled={action.isPending} onClick={()=>submit("stop")}>{t("stopTracking")}</Button></div>}
    {action.isError && <p role="alert">{t("conflict")}</p>}
    <h2>{t("trackVersions")}</h2>
    {versions.isError && <p role="alert">{t("recordError")}</p>}
    <ul>{versions.data?.pages.flatMap(p=>p.items).map(v=><li key={v.result_ref}><a href={report(v.result_ref)}>{v.decision_through}</a></li>)}</ul>
    {versions.hasNextPage && <Button variant="outline" onClick={()=>void versions.fetchNextPage()}>{t("moreRecords")}</Button>}
  </section>;
}

export function ForwardTracking(){
  const {t}=useTranslation("projects"),id=new URLSearchParams(window.location.search).get("track");
  const list=useInfiniteQuery({queryKey:["forward-list"],initialPageParam:"",enabled:!id,
    queryFn:({signal,pageParam})=>request<Page<Track>>(base+(pageParam?"?cursor="+encodeURIComponent(pageParam):""),signal),
    getNextPageParam:page=>page.next_cursor??undefined});
  if(id)return <TrackDetail key={id} id={id}/>;
  return <section className="space-y-4"><h1 className="text-xl">{t("tracking")}</h1>
    {list.isPending?<p role="status">{t("loading")}</p>:list.isError?<p role="alert">{t("recordError")}</p>:
      <ul>{list.data.pages.flatMap(p=>p.items).map(row=><li key={row.forward_test_id}><a href={"/daily-tracks?"+new URLSearchParams({track:row.forward_test_id})}>
        {t("trackFrom")} {row.first_session} · {t("trackThrough")} {row.decision_through??"—"} · {row.forward_test_id}</a></li>)}</ul>}
    {list.hasNextPage && <Button variant="outline" onClick={()=>void list.fetchNextPage()}>{t("moreRecords")}</Button>}
  </section>;
}
