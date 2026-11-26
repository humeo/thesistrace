import { useLayoutEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ArrowClockwise, ArrowLeft, CaretRight, MagnifyingGlass, Stack } from "@phosphor-icons/react";
import { Link, useSearchParams } from "react-router";
import { Button, buttonVariants } from "../components/ui/button";
import { InputGroup, InputGroupAddon, InputGroupInput } from "../components/ui/input-group";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "../components/ui/table";
import { catalogLabel, fieldDisplay } from "../i18n/catalog";
import { fields } from "../data/language-catalog.json";
import { ConsoleSelect } from "./ConsoleSelect";
import { request } from "./workspace-request";

type Coverage = {available_from:string; available_to:string; published_through:string|null; known_gaps:{from:string;to:string}[]};
type Directory = {data_ref:string|null; coverage:Coverage|null; fields:Record<string,string>; family_coverage:Record<string,Coverage>};
const names: Record<string,string> = {
  "equity.eod_price":"日线行情", "equity.daily_basic":"每日基本面",
  "equity.financial_pit":"财务报表", "equity.financial_indicator":"财务指标",
};
const reference = [
  ["研究交易日历","确定研究交易日、回看窗口与调仓日期"],
  ["证券基本信息","识别证券与上市区间"],
  ["复权因子","处理公司行动造成的价格变化"],
  ["交易状态","识别停牌和不可交易的交易日"],
  ["涨跌停价","约束回测的成交价格"],
  ["基础股票池","限定研究中的候选证券"],
  ["流动性股票池","按流动性限制可选标的"],
  ["行业归属","按历史行业归属对齐和分组"],
  ["首次交易","确定证券首次交易的日期"],
  ["基准指数","在报告中比较策略与基准收益"],
];
const availabilityOptions = [{value:"available",label:"可用字段"},{value:"all",label:"全部字段"},{value:"missing",label:"尚无覆盖"}];
const familyOptions = [{value:"all",label:"全部数据集"},...Object.entries(names).map(([value,label])=>({value,label}))];
const definitions = fields.map(field=>({...field,...fieldDisplay(field.field_id,"zh-CN")}));

export function PublishedData() {
  const [params,setParams] = useSearchParams();
  const [refreshed,setRefreshed] = useState(false);
  const [first,setFirst] = useState(0);
  const scroller = useRef<HTMLDivElement>(null);
  const directory = useQuery({queryKey:["data-overview","directory"],queryFn:({signal})=>request<Directory>("/api/data?view=directory",signal)});
  const data = directory.data;
  const family = params.get("family") ?? "all";
  const mode = params.get("available") ?? (data?.data_ref ? "available" : "all");
  const search = params.get("q") ?? "";
  const selected = definitions.find(field=>field.identifier===params.get("field"));
  function location(key:string,value:string) {
    const next = new URLSearchParams(params);
    if(value) next.set(key,value); else next.delete(key);
    return next;
  }
  function to(key:string,value:string) {
    const next = location(key,value);
    return "/data"+(next.size?"?"+next:"");
  }
  function coverage(id:string) {
    const family = data?.fields[id];
    return family ? data?.family_coverage[family] : undefined;
  }
  const available = (id:string)=>Boolean(coverage(id)?.published_through);
  const term = search.trim().toLowerCase();
  const rows = definitions.filter(field=>(family==="all"||field.family_id===family) &&
    (mode==="all"||available(field.identifier)===(mode==="available")) &&
    (!term||[field.identifier,field.name,field.description,field.field_id].some(v=>v.toLowerCase().includes(term))));
  useLayoutEffect(()=>{
    if(scroller.current)scroller.current.scrollTop=0;
    setFirst(0);
  },[family,mode,search]);
  const showReference = params.get("view")==="reference";
  const clear = <Link to={to(showReference?"view":"field","")} className={buttonVariants({variant: "ghost", size: "sm"})}>
    <ArrowLeft/>{showReference?"数据":"字段目录"}</Link>;
  if (!data && directory.isPending) return <p role="status">正在读取数据目录…</p>;
  if (!data) return <section><p role="alert">数据目录读取失败</p><Button onClick={()=>void directory.refetch()}>重试</Button></section>;
  if (showReference) return <section className="console-directory">{clear}<h1>研究参考数据</h1>
    <dl className="console-data-facts">{reference.map(([name,usage])=><div key={name}><dt>{name}</dt><dd>{usage}</dd></div>)}</dl>
  </section>;
  if (selected) {
    const span = coverage(selected.identifier);
    return <section className="console-directory">{clear}<h1>{selected.name}</h1><p>{selected.description}</p>
      <dl className="console-data-facts">
        <div><dt>数据集</dt><dd>{names[selected.family_id]}</dd></div>
        <div><dt>表达式标识</dt><dd><code>{selected.identifier}</code></dd></div>
        <div><dt>单位</dt><dd>{catalogLabel("units",selected.unit,"zh-CN")}</dd></div>
        <div><dt>何时可用</dt><dd>{catalogLabel("availability",selected.availability,"zh-CN")}</dd></div>
        <div><dt>数据覆盖范围</dt><dd>{span?span.available_from+" — "+span.available_to:"尚无覆盖"}</dd></div>
        <div><dt>覆盖至</dt><dd>{span?.published_through??"尚无覆盖"}</dd></div>
        <div><dt>可用性</dt><dd>{available(selected.identifier)?"可用":"尚无覆盖"}</dd></div>
        {Boolean(span?.known_gaps.length)&&<div><dt>已知缺口</dt><dd>{span?.known_gaps.map(g=>g.from+" — "+g.to).join("、")}</dd></div>}
      </dl><h2>表达式示例</h2><code>{selected.example||selected.identifier}</code>
    </section>;
  }
  return <section className="console-directory">
    <header><h1>数据</h1><Button variant="outline" size="sm" disabled={directory.isFetching} onClick={async()=>{
      setRefreshed(false);
      const result=await directory.refetch();
      setRefreshed(result.isSuccess);
    }}><ArrowClockwise/>{directory.isFetching?"正在刷新":"刷新"}</Button></header>
    <div><small>最新可用交易日</small><div className="console-data-date">{data.coverage?.published_through??"尚无覆盖"}</div></div>
    {refreshed && <small role="status">已刷新</small>}
    {directory.isError && <p role="alert">刷新失败，当前显示上次读取的数据。</p>}
    <header><h2>可用数据集</h2><Link to={to("view","reference")} className={buttonVariants({variant: "outline", size: "sm"})}><Stack/>研究参考数据</Link></header>
    <div className="console-data-families">{Object.entries(names).map(([key,label])=>{
      const members=definitions.filter(f=>f.family_id===key);
      return <Button key={key} variant="outline" aria-pressed={family===key} onClick={()=>setParams(location("family",family===key?"":key))}>
        <strong>{label}</strong><small>{members.filter(f=>available(f.identifier)).length} / {members.length} 个字段可用</small>
        <small>{data.family_coverage[key]?.published_through??"尚无覆盖"}</small>
      </Button>;
    })}</div>
    <header><h2>字段目录</h2><small>当前可用 {definitions.filter(f=>available(f.identifier)).length} / {definitions.length}</small></header>
    <div className="console-data-filters">
      <InputGroup><InputGroupAddon><MagnifyingGlass/></InputGroupAddon><InputGroupInput aria-label="搜索字段" placeholder="搜索字段名称、标识或说明" value={search}
        onChange={e=>setParams(location("q",e.target.value),{replace:true})}/></InputGroup>
      <ConsoleSelect label="数据集" options={familyOptions} value={family} onChange={v=>setParams(location("family",v))}/>
      <ConsoleSelect label="字段可用性" options={availabilityOptions} value={mode} onChange={v=>setParams(location("available",v))}/>
    </div>
    <div className="console-fields-table" ref={scroller} onScroll={e=>setFirst(Math.max(0,Math.min(rows.length-10,Math.floor(e.currentTarget.scrollTop/42))))}>
      <Table aria-label="字段目录"><TableHeader><TableRow>{["字段名称","表达式标识","数据集","单位","可用性","覆盖至",""].map(s=><TableHead key={s}>{s}</TableHead>)}</TableRow></TableHeader>
        <TableBody>{rows.map(field=><TableRow key={field.identifier}>
          <TableCell><Link to={to("field",field.identifier)}>{field.name}</Link></TableCell><TableCell><code>{field.identifier}</code></TableCell>
          <TableCell>{names[field.family_id]}</TableCell><TableCell>{catalogLabel("units",field.unit,"zh-CN")}</TableCell>
          <TableCell>{available(field.identifier)?"可用":"尚无覆盖"}</TableCell><TableCell>{coverage(field.identifier)?.published_through??"—"}</TableCell>
          <TableCell><Link to={to("field",field.identifier)} aria-label={"查看"+field.name} className={buttonVariants({variant: "ghost", size: "icon-sm"})}><CaretRight/></Link></TableCell>
        </TableRow>)}</TableBody></Table>
    </div>
    {rows.length?<small>第 {first+1}–{Math.min(first+10,rows.length)} 条　共 {rows.length} 条</small>:<p>没有符合条件的字段</p>}
  </section>;
}
