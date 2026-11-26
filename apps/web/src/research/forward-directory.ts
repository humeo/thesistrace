import {queryOptions, useQueries, useQuery} from "@tanstack/react-query";
import {request} from "./workspace-request";

export type TrackMetrics={daily_return:number|null;cumulative_return:number|null;max_drawdown:number|null};
export type MissingInput={session:string;catalog_id:string};
export type TrackRow=TrackMetrics & {id:string;name:string;state:string;first_session:string;decision_through:string|null;
  result_ref:string|null;indexed_ref:string|null;advance_state:string|null;blocked_reason:{message:string;missing_input?:MissingInput}|null};
type TrackPage={items:TrackRow[];after:string|null};
export const trackPath=(id:string)=>"/api/forward-tests/"+encodeURIComponent(id);
export function trackLink(id:string,ref?:string) {
  return "/daily-tracks?"+new URLSearchParams(ref?{track:id,report:ref}:{track:id});
}
export const queryKey=["forward-directory"];
export function useTracks(){
  return useQuery({queryKey,queryFn:async({signal})=>{
    const rows:TrackRow[]=[];
    let after:string|null=null;
    do{
      const page:TrackPage=await request("/api/workspace/tracks"+(after?"?"+new URLSearchParams({after}):""),signal);
      rows.push(...page.items);
      after=page.after;
    }while(after!==null);
    return rows;
  },refetchInterval:q=>q.state.data?.some(t=>inProgress(t))?2500:false});
}
export function inProgress(row:TrackRow){
  return row.state==="stopping"||row.advance_state==="queued"||row.advance_state==="running";
}
export function metricsQuery(id:string,ref:string){
  return queryOptions({queryKey:["forward-metrics",id,ref],staleTime:Infinity,queryFn:({signal})=>
    request<TrackMetrics>("/api/workspace/tracks/"+encodeURIComponent(id)+"/reports/"+encodeURIComponent(ref)+"/metrics",signal)});
}
export function useTrackMetrics(rows:TrackRow[]){
  const missing=rows.filter(row=>row.result_ref && row.result_ref!==row.indexed_ref);
  const values=useQueries({queries:missing.map(row=>metricsQuery(row.id,row.result_ref!))});
  const byRef=new Map(missing.map((row,i)=>[row.result_ref,values[i]]));
  return {items:rows.map(row=>({...row,...byRef.get(row.result_ref)?.data})),loading:values.some(q=>q.isPending),error:values.some(q=>q.isError)};
}
export function metric(value:number|null|undefined,drawdown=false){
  if(value==null)return "—";
  return new Intl.NumberFormat("zh-CN",{style:"percent",minimumFractionDigits:2,maximumFractionDigits:2,signDisplay:drawdown?"auto":"exceptZero"}).format(drawdown?Math.abs(value):value);
}
export function trackStatus(row:TrackRow,through:string|null){
  if(row.state==="stopped")return "已停止";
  if(row.state==="stopping")return "正在停止";
  if(inProgress(row))return "更新中";
  if(row.state==="blocked")return "等待数据";
  if(!row.result_ref)return "尚无报告";
  return through && row.decision_through && through>row.decision_through ? "可更新" : "已是最新";
}
export function statusReason(row:TrackRow,status:string){
  const missing=row.blocked_reason?.missing_input;
  switch(status){
    case "等待数据":return missing?"等待 "+missing.session+" 的必要数据（"+missing.catalog_id+"）。":row.blocked_reason?.message||"正在等待必要数据。";
    case "已停止":return "已停止计算后续交易日，已有报告仍可查看。";
    case "正在停止":return "正在结束本次更新，已有报告仍可查看。";
    case "可更新":return "已有较新的可用数据。更新追踪后将继续计算后续交易日。";
    case "更新中":return row.result_ref?"正在计算后续交易日。当前保留上一份报告的指标。":"正在计算首份追踪报告。";
    case "尚无报告":return "尚无已发布报告。可以更新追踪以计算可用交易日。";
    default:return "已追踪至最新可用交易日。";
  }
}
