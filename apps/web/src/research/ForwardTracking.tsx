import {useRef,useState} from "react";
import {useInfiniteQuery,useMutation,useQueries,useQuery,useQueryClient} from "@tanstack/react-query";
import {ArrowClockwise,ArrowLeft,Info,MagnifyingGlass} from "@phosphor-icons/react";
import {Link,useSearchParams} from "react-router";
import {Button,buttonVariants} from "../components/ui/button";
import {Dialog,DialogContent,DialogTitle} from "../components/ui/dialog";
import {InputGroup,InputGroupAddon,InputGroupInput} from "../components/ui/input-group";
import {Table,TableBody,TableCell,TableHead,TableHeader,TableRow} from "../components/ui/table";
import {ConsoleSelect} from "./ConsoleSelect";
import {inProgress,metric,metricsQuery,queryKey,statusReason,trackLink,trackPath,trackStatus,useTrackMetrics,useTracks,type TrackRow} from "./forward-directory";
import {request,RequestFailure} from "./workspace-request";

type Publication={result_ref:string;decision_through:string;published_at:string};
type Publications={items:Publication[];next_cursor:string|null};
const labels=["可更新","更新中","尚无报告","等待数据","已是最新","正在停止","已停止"];
const orderOptions=[["ready","可更新优先"],["cumulative_return","累计收益最高"],["max_drawdown","最大回撤最小"],
  ["daily_return","当日收益最高"],["first_session","最近开始追踪"],["decision_through","结果日期最近"]].map(([value,label])=>({value,label}));
const explanations=[["当日收益","最近一份报告覆盖的交易日，相对前一交易日的收益。"],["累计收益","从该策略开始追踪到报告日的总收益。"],
  ["最大回撤","追踪期间净值从前期高点到随后低点的最大跌幅。"],["结果截至","最近一份已完成报告覆盖的交易日。"]];
type Receipt={state:string;outcome?:string;reason?:{missing_input?:{session:string;catalog_id:string}}|null};
type Action={id:string;name:"refresh"|"stop";key:string};
function useTrackCommands(){
  const cache=useQueryClient();
  const attempt=useRef<Action|null>(null);
  const [receipt,setReceipt]=useState<{id:string;prior:string|null;message:string;queued:boolean}|null>(null);
  const write=useMutation({mutationFn:({id,name,key}:Action)=>request<Receipt>(trackPath(id)+"/"+name,undefined,"POST",{request_id:key}),
    onSuccess:async(result,cmd)=>{
      const previous=cache.getQueryData<TrackRow[]>(queryKey)?.find(row=>row.id===cmd.id)?.result_ref??null;
      const queued=["queued","already_queued"].includes(result.outcome??"");
      const reason=result.reason?.missing_input;
      const message=cmd.name==="stop"?(result.state==="stopping"?"正在结束当前更新。":"已停止追踪，已有报告仍可查看。"):
        queued?"已受理更新，正在计算后续交易日。":result.outcome==="waiting_for_data"?
          (reason?"等待 "+reason.session+" 的必要数据（"+reason.catalog_id+"）。":"仍在等待必要数据。"):"已追踪至最新可用交易日。";
      setReceipt({id:cmd.id,prior:previous,message,queued});
      attempt.current=null;
      await cache.invalidateQueries({queryKey});
    }});
  function run(row:TrackRow,name:Action["name"]){
    if(write.isPending)return;
    if(attempt.current?.id!==row.id||attempt.current.name!==name)attempt.current={id:row.id,name,key:crypto.randomUUID()};
    setReceipt(null);
    write.mutate(attempt.current);
  }
  return {run,busy:write.isPending,receipt,error:write.isError?(write.error instanceof RequestFailure && write.error.status===409?
    "当前状态或追踪额度已发生变化，请刷新列表后重试。":"操作失败，请重试。"):null};
}
type Commands=ReturnType<typeof useTrackCommands>;
function Notices({row,commands}:{row:TrackRow|undefined;commands:Commands}){
  const receipt=commands.receipt;
  if(commands.error)return <p role="alert">{commands.error}</p>;
  if(!receipt || !row)return null;
  return <p role="status">{receipt.queued&&row.result_ref!==receipt.prior?"已取得新报告，结果截至 "+row.decision_through+"。":receipt.message}</p>;
}

function TrackReport({row,id,refId}:{row?:TrackRow;id:string;refId:string}){
  const result=useQuery(metricsQuery(id,refId));
  const manifest=useQuery({queryKey:["result",refId],queryFn:({signal})=>request<{last_valued_at:string;coverage:{window:{from:string;to:string}};owner:{forward_test_id?:string}}>("/api/results/"+encodeURIComponent(refId),signal)});
  if(result.isPending||manifest.isPending)return <p role="status">正在打开追踪报告…</p>;
  if(result.isError||manifest.isError||manifest.data.owner.forward_test_id!==id)return <p role="alert">无法打开这份追踪报告。</p>;
  return <section className="console-tracks"><Link to={row?trackLink(id):"/daily-tracks"} className={buttonVariants({variant: "ghost", size: "sm"})}><ArrowLeft/>{row?"返回策略详情":"每日追踪"}</Link>
    <h1>追踪报告</h1><p>截至 {manifest.data.last_valued_at.slice(0,10)} 收盘</p>
    <dl className="console-data-facts">{row&&<div><dt>策略</dt><dd>{row.name}</dd></div>}<div><dt>本期累计收益</dt><dd>{metric(result.data.cumulative_return)}</dd></div>
      {row?<div><dt>开始追踪</dt><dd>{row.first_session}</dd></div>:<div><dt>报告区间</dt><dd>{manifest.data.coverage.window.from} — {manifest.data.coverage.window.to}</dd></div>}</dl></section>;
}

function TrackDetail({row,through,commands}:{row:TrackRow;through:string|null;commands:Commands}){
  const [confirm,setConfirm]=useState(false);
  const detail=useQuery({queryKey:["forward",row.id],queryFn:({signal})=>request<{initial_state:{amount:string;currency:string}}>(trackPath(row.id),signal)});
  const versions=useInfiniteQuery({queryKey:["forward-versions",row.id,row.result_ref],initialPageParam:"",
    queryFn:({signal,pageParam})=>request<Publications>(trackPath(row.id)+"?"+new URLSearchParams({view:"publications",...(pageParam?{cursor:pageParam}:{})}),signal),
    getNextPageParam:p=>p.next_cursor??undefined});
  const history=versions.data?.pages.flatMap(p=>p.items)??[];
  const metrics=useQueries({queries:history.map(v=>metricsQuery(row.id,v.result_ref))});
  const current=metrics[history.findIndex(v=>v.result_ref===row.result_ref)]?.data??row;
  const status=trackStatus(row,through);
  return <section className="console-tracks">
    <Link to="/daily-tracks" className={buttonVariants({variant: "ghost", size: "sm"})}><ArrowLeft/>每日追踪</Link>
    <header><div><h1>{row.name}</h1><p>开始追踪　{row.first_session}　　结果截至　{row.decision_through??"—"}</p></div>
      {row.state!=="stopped" && <div className="flex gap-2">
        <Button variant="outline" size="sm" disabled={commands.busy||inProgress(row)} onClick={()=>commands.run(row,"refresh")}>{status==="等待数据"?"重试更新":"更新追踪"}</Button>
        <Button variant="ghost" size="sm" disabled={commands.busy||row.state==="stopping"} onClick={()=>setConfirm(true)}>停止追踪</Button>
      </div>}</header>
    <dl className="console-metrics"><div><dt>当日收益</dt><dd>{metric(current.daily_return)}</dd></div><div><dt>累计收益</dt><dd>{metric(current.cumulative_return)}</dd></div>
      <div><dt>最大回撤</dt><dd>{metric(current.max_drawdown,true)}</dd></div></dl>
    <p role="status">{statusReason(row,status)}</p><Notices row={commands.receipt?.id===row.id?row:undefined} commands={commands}/>
    {detail.data && <small>初始账户　{detail.data.initial_state.amount} {detail.data.initial_state.currency} · 初始空仓</small>}
    <h2>历史追踪报告</h2>
    {versions.isError||metrics.some(m=>m.isError)?<p role="alert">部分报告数据读取失败。<Button variant="ghost" onClick={()=>{void versions.refetch();for(const m of metrics)if(m.isError)void m.refetch();}}>重新读取</Button></p>:null}
    {versions.isPending?<p role="status">正在读取报告…</p>:history.length?
      <Table aria-label="历史追踪报告"><TableHeader><TableRow><TableHead>报告截至交易日</TableHead><TableHead>累计收益</TableHead></TableRow></TableHeader><TableBody>
        {history.map((v,i)=><TableRow key={v.result_ref}><TableCell><Link to={trackLink(row.id,v.result_ref)}>{v.decision_through}</Link></TableCell>
          <TableCell>{metric(metrics[i].data?.cumulative_return)}</TableCell></TableRow>)}</TableBody></Table>:<p>尚无已发布报告。</p>}
    {versions.hasNextPage&&<Button variant="outline" onClick={()=>void versions.fetchNextPage()}>查看更多报告</Button>}
    {confirm&&<Dialog open onOpenChange={value=>setConfirm(value)}><DialogContent closeLabel="关闭"><DialogTitle>停止追踪？</DialogTitle>
      <p>{row.name} 将停止计算后续交易日，已有报告仍可查看。</p><div className="flex justify-end gap-2">
        <Button variant="outline" onClick={()=>setConfirm(false)}>取消</Button><Button variant="destructive" onClick={()=>{setConfirm(false);commands.run(row,"stop");}}>停止追踪</Button>
      </div></DialogContent></Dialog>}
  </section>;
}

function TrackList({rows,through,commands,refresh,refreshing}:{rows:TrackRow[];through:string|null;commands:Commands;refresh:()=>Promise<boolean>;refreshing:boolean}){
  const [params,setParams]=useSearchParams();
  const search=params.get("q")??"",state=params.get("state")??"all",order=params.get("sort")??"ready";
  const page=Math.max(1,Math.floor(Number(params.get("page"))||1));
  const [help,setHelp]=useState(false),[refreshed,setRefreshed]=useState(false);
  const matching=rows.filter(row=>row.name.toLocaleLowerCase().includes(search.trim().toLocaleLowerCase())&&(state==="all"||state===trackStatus(row,through)));
  const projected=useTrackMetrics(matching);
  const sorted=projected.items.slice().sort((a,b)=>{
    let difference=0;
    if(order==="ready")difference=labels.indexOf(trackStatus(a,through))-labels.indexOf(trackStatus(b,through));
    if(order==="first_session"||order==="decision_through")difference=(b[order]??"").localeCompare(a[order]??"");
    if(order==="daily_return"||order==="cumulative_return"||order==="max_drawdown"){
      const left=a[order],right=b[order];
      difference=left==null?Number(right!=null):right==null?-1:order==="max_drawdown"?Math.abs(left)-Math.abs(right):right-left;
    }
    return difference||b.first_session.localeCompare(a.first_session)||a.name.localeCompare(b.name,"zh-CN")||a.id.localeCompare(b.id);
  });
  const maxPage=Math.max(1,Math.ceil(sorted.length/10)),current=Math.min(page,maxPage),from=(current-1)*10;
  function change(key:string,value:string){
    const next=new URLSearchParams(params);next.delete("page");
    if(value)next.set(key,value);else next.delete(key);
    setParams(next,{replace:key==="q"});
  }
  return <section className="console-tracks"><header><div><h1>每日追踪</h1><small>研究数据截至 {through??"尚无覆盖"}</small></div><div className="flex gap-2">
    <Button variant="ghost" size="sm" onClick={()=>setHelp(true)}><Info/>指标说明</Button>
    <Button variant="ghost" size="sm" disabled={refreshing} onClick={async()=>{setRefreshed(false);setRefreshed(await refresh());}}><ArrowClockwise/>刷新列表</Button></div></header>
    <div className="console-track-filters"><InputGroup><InputGroupAddon><MagnifyingGlass/></InputGroupAddon><InputGroupInput value={search} placeholder="搜索策略名称" aria-label="搜索策略名称" onChange={e=>change("q",e.target.value)}/></InputGroup>
      <ConsoleSelect label="追踪状态" value={state} onChange={v=>change("state",v)} options={[{value:"all",label:"全部状态"},...labels.map(v=>({value:v,label:v}))]}/>
      <ConsoleSelect label="追踪排序" value={order} onChange={v=>change("sort",v)} options={orderOptions}/></div>
    {refreshed&&<small role="status">已刷新追踪列表</small>}
    <Notices row={rows.find(row=>row.id===commands.receipt?.id)} commands={commands}/>
    {projected.error && <p role="alert">部分报告指标暂时无法读取。请刷新列表重试。</p>}
    <Table aria-label="追踪策略"><TableHeader><TableRow>{["策略名称","当日收益","累计收益","最大回撤","结果截至","追踪状态","操作"].map(name=><TableHead key={name}>{name}</TableHead>)}</TableRow></TableHeader>
      <TableBody>{sorted.slice(from,from+10).map(row=>{
        const status=trackStatus(row,through);
        return <TableRow key={row.id}><TableCell><Link to={trackLink(row.id)}>{row.name}</Link><small>{row.first_session} 开始追踪</small></TableCell>
          <TableCell>{metric(row.daily_return)}</TableCell><TableCell>{metric(row.cumulative_return)}</TableCell><TableCell>{metric(row.max_drawdown,true)}</TableCell>
          <TableCell>{row.decision_through??"—"}</TableCell><TableCell>{status}</TableCell><TableCell>
            {["可更新","等待数据","尚无报告"].includes(status)?<Button variant="outline" size="sm" disabled={commands.busy} onClick={()=>commands.run(row,"refresh")}>{status==="等待数据"?"重试更新":"更新追踪"}</Button>:
            <Link to={trackLink(row.id)} className={buttonVariants({variant: "ghost", size: "sm"})}>查看详情</Link>}</TableCell></TableRow>;
      })}</TableBody></Table>
    {!sorted.length&&<p>{rows.length?"没有符合条件的策略":"还没有追踪策略。"}</p>}
    <footer><small>{sorted.length?"第 "+(from+1)+"–"+Math.min(from+10,sorted.length)+" 条　·　每页 10 条":"共 0 条"}</small><div className="flex gap-2">
      <Button variant="outline" size="sm" disabled={current<=1} onClick={()=>change("page",String(current-1))}>上一页</Button>
      <Button variant="outline" size="sm" disabled={current>=maxPage} onClick={()=>change("page",String(current+1))}>下一页</Button></div></footer>
    {help&&<Dialog open onOpenChange={v=>setHelp(v)}><DialogContent closeLabel="关闭"><DialogTitle>指标说明</DialogTitle>
      <dl className="grid gap-4">{explanations.map(([name,text])=><div key={name}><dt>{name}</dt><dd className="text-muted-foreground">{text}</dd></div>)}</dl>
      <Button variant="outline" className="justify-self-end" onClick={()=>setHelp(false)}>关闭</Button></DialogContent></Dialog>}
  </section>;
}

export function ForwardTracking(){
  const [params]=useSearchParams();
  const list=useTracks(),cache=useQueryClient(),commands=useTrackCommands();
  const coverage=useQuery({queryKey:["data-overview"],queryFn:({signal})=>request<{coverage:{published_through:string|null}|null}>("/api/data",signal)});
  const through=coverage.data?.coverage?.published_through??null;
  const id=params.get("track"),ref=params.get("report"),row=list.data?.find(r=>r.id===id);
  if(list.isPending)return <p role="status">正在读取每日追踪…</p>;
  if(list.isError)return <section><p role="alert">追踪列表读取失败。</p><Button onClick={()=>void list.refetch()}>重试</Button></section>;
  if(id&&ref)return <TrackReport row={row} id={id} refId={ref}/>;
  if(id&&!row)return <p role="alert">找不到这项追踪策略。</p>;
  if(row)return <TrackDetail key={row.id} row={row} through={through} commands={commands}/>;
  return <TrackList rows={list.data} through={through} commands={commands} refreshing={list.isFetching||coverage.isFetching} refresh={async()=>{
    const [all,head]=await Promise.all([list.refetch(),coverage.refetch(),cache.refetchQueries({queryKey:["forward-metrics"],type:"active",predicate:q=>q.state.status==="error"})]);
    return all.isSuccess&&head.isSuccess;
  }}/>;
}
