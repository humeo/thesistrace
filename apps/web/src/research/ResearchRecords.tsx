import {Fragment,useEffect,useRef,useState} from "react";
import {useInfiniteQuery,useMutation,useQuery,useQueryClient} from "@tanstack/react-query";
import {Link,useSearchParams} from "react-router";
import {Button} from "../components/ui/button";
import {CaretDown,DotsThree,Folder as FolderIcon,FolderPlus,MagnifyingGlass,SortDescending} from "@phosphor-icons/react";
import {DropdownMenu,DropdownMenuContent,DropdownMenuGroup,DropdownMenuItem,DropdownMenuSub,DropdownMenuSubContent,
  DropdownMenuSubTrigger,DropdownMenuTrigger} from "../components/ui/dropdown-menu";
import {Dialog,DialogContent,DialogTitle} from "../components/ui/dialog";
import {Input} from "../components/ui/input";
import {InputGroup,InputGroupAddon,InputGroupInput} from "../components/ui/input-group";
import {Pagination,PaginationContent,PaginationItem,PaginationEllipsis} from "../components/ui/pagination";
import {Textarea} from "../components/ui/textarea";
import {ConsoleSelect as Choice} from "./ConsoleSelect";
import {Table,TableBody,TableCell,TableHead,TableHeader,TableRow} from "../components/ui/table";
import {useTranslation} from "../i18n";
import {folderDisplayName} from "./folders";
import type {ExperimentState} from "./ExperimentSummary";
import {request,RequestFailure} from "./workspace-request";

type Folder={folder_id:string;name:string;kind:"regular"|"default"|"batch_system"};
type Row={experiment_id:string;state:ExperimentState;name:string;hypothesis:string|null;kind?:string;folder_id:string;
  result_ref:string|null;period?:{decision_from:string;decision_to:string};
  created_at?:string;metrics?:{value:number|null;key:{id:string;horizon_sessions?:number;period:{from:string;to:string}}}[]};
type Page<T>={items:T[];next_cursor:string|null};
type Editor={type:"record";row:Row}|{type:"newFolder"}|{type:"folder";folder:Folder;remove?:boolean};
function Organize({editor,folders,close,onSaved,loadMore}:{editor:Editor;folders:Array<{value:string;label:string}>;close:()=>void;
  onSaved:(deleted:boolean)=>Promise<void>;loadMore?:()=>void}) {
  const {t}=useTranslation("projects");
  const row=editor.type==="record"?editor.row:null;
  const folder=editor.type==="folder"?editor.folder:null;
  const [name,setName]=useState(row?.name??folder?.name??"");
  const [note,setNote]=useState(row?.hypothesis??"");
  const [folderId,setFolderId]=useState(row?.folder_id??"folder_default");
  const [confirm,setConfirm]=useState(editor.type==="folder" && !!editor.remove);
  const fields=row?{...(name!==row.name && {name:name.trim()}),...(note!==(row.hypothesis??"") && {hypothesis:note||null}),
    ...(folderId!==row.folder_id && {folder_id:folderId})}:{name:name.trim()};
  const attempt=useRef({intent:"",key:""});
  const write=useMutation({mutationFn:async(remove:boolean)=>{
    const url=row?"/api/experiments/"+encodeURIComponent(row.experiment_id):"/api/research-folders"+(folder?"/"+encodeURIComponent(folder.folder_id):"");
    const method=remove?"DELETE":editor.type==="newFolder"?"POST":"PATCH";
    const intent=JSON.stringify([url,method,remove?null:fields]);
    if(attempt.current.intent!==intent)attempt.current={intent,key:crypto.randomUUID()};
    const key=attempt.current.key;
    return remove?request(url,undefined,method,undefined,{"Idempotency-Key":key}):
      request(url,undefined,method,{...fields,request_id:key});
  },onSuccess:async(_receipt,deleted)=>{await onSaved(deleted);close();}});
  const canDelete=folder || (row && ["succeeded","failed","cancelled"].includes(row.state));
  return <Dialog open onOpenChange={open=>{if(!open&&!write.isPending)close();}}><DialogContent>
    <DialogTitle>{t(row?"organize":folder?"foldEdit":"foldNew")}</DialogTitle>
    <form className="space-y-3" onSubmit={ev=>{ev.preventDefault();write.mutate(false);}}>
      <label className="grid gap-1">{t(row?"recordName":"folderName")}<Input maxLength={200} required value={name} onChange={ev=>setName(ev.target.value)}/></label>
      {row && <><label className="grid gap-1">{t("note")}<Textarea maxLength={1024} value={note} onChange={ev=>setNote(ev.target.value)}/></label>
        <Choice label={t("folder")} value={folderId} options={folders} onChange={setFolderId}/>
        {loadMore && <Button type="button" variant="ghost" onClick={loadMore}>{t("moreFolders")}</Button>}</>}
      {write.isError && <p role="alert">{t(write.error instanceof RequestFailure && write.error.status===409?"conflict":"error")}</p>}
      <div className="flex justify-between gap-3">
        {canDelete && <Button type="button" variant={confirm?"destructive":"ghost"} disabled={write.isPending}
          onClick={()=>confirm?write.mutate(true):setConfirm(true)}>{t(confirm?"confirmDelete":row?"deleteRecord":"deleteFolder")}</Button>}
        <Button type="submit" disabled={write.isPending||!name.trim()||!Object.keys(fields).length}>{t("save")}</Button>
      </div>
    </form>
  </DialogContent></Dialog>;
}

export default function ResearchRecords() {
  const {t}=useTranslation("projects");
  const {t:folderText}=useTranslation("research");
  const client=useQueryClient();
  const [editor,setEditor]=useState<Editor|null>(null);
  const [params,setParams]=useSearchParams();
  const folder=params.get("folder")??"",search=params.get("q")??"",sort=params.get("sort")??"created_desc";
  const kind=params.get("kind")??"all",horizon=params.get("horizon")??"5";
  const page=Math.max(1,Math.min(9999999,Number(params.get("page"))||1));
  const size=[10,25,50].includes(Number(params.get("size")))?Number(params.get("size")):10;
  const [draft,setDraft]=useState(search);
  const searchTimer=useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(()=>{ setDraft(search); return ()=>clearTimeout(searchTimer.current); },[search]);
  const token=useRef<{key:string;snapshot:string}|null>(null);
  function change(key:string,value:string) {
    setParams(current=>{const next=new URLSearchParams(current);if(value)next.set(key,value);else next.delete(key);
      if(key!=="page")next.delete("page");return next;});
  }
  const setFolder=(value:string)=>change("folder",value),setSearch=(value:string)=>change("q",value);
  const folderQuery=useInfiniteQuery({queryKey:["research-folders"],initialPageParam:null as string|null,
    queryFn:({pageParam,signal})=>request<Page<Folder>>("/api/research-folders?"+new URLSearchParams({limit:"100",...(pageParam&&{cursor:pageParam})}),signal),
    getNextPageParam:p=>p.next_cursor});
  const folders=folderQuery.data?.pages.flatMap(p=>p.items)??[];
  const options=folders.map(f=>({value:f.folder_id,label:folderDisplayName({id:f.folder_id,name:f.name})}));
  const selected=folders.find(f=>f.folder_id===folder);
  const ranking=sort.startsWith("rank_")?"mean_daily_rank_ic":sort.startsWith("return_")?"total_return":null;
  const listIdentity=JSON.stringify([search,folder,sort,kind,horizon,size]);
  const records=useQuery({queryKey:["experiments","records",listIdentity,page],
    queryFn:async({signal})=>{
      const q=new URLSearchParams({page:String(page),limit:String(size),filters:JSON.stringify({
        ...(search&&{q:search}),...(folder&&{folder_id:folder}),...(kind!=="all"&&{kinds:[kind]})}),
        order_by:JSON.stringify({field:ranking?"metric":"created_at",direction:sort.endsWith("_asc")?"asc":"desc"})});
      for(const field of ["name","folder_id","kind","hypothesis","result_ref","period","metrics","created_at"])q.append("select",field);
      if(ranking)q.set("metric",JSON.stringify({key:{id:ranking,version:"1",...(ranking==="mean_daily_rank_ic"&&{horizon_sessions:Number(horizon)})}}));
      if(token.current?.key===listIdentity)q.set("snapshot",token.current.snapshot);
      const data=await request<{items:Row[];total:number;snapshot:string}>("/api/workspace/records?"+q,signal);
      if(!signal.aborted)token.current={key:listIdentity,snapshot:data.snapshot};
      return data;
    }});
  async function refresh(){
    token.current=null;
    await Promise.all([client.invalidateQueries({queryKey:["research-folders"]}),client.invalidateQueries({queryKey:["experiments"]})]);
  }
  const loadFolders=folderQuery.hasNextPage?()=>void folderQuery.fetchNextPage():undefined;
  const sorted=[["created_desc","最近创建"],["created_asc","最早创建"],["rank_desc","Rank IC 从高到低"],["rank_asc","Rank IC 从低到高"],
    ["return_desc","累计收益从高到低"],["return_asc","累计收益从低到高"]].map(([value,label])=>({value,label}));
  const rows=records.data?.items??[],total=records.data?.total??0,maxPage=Math.max(1,Math.ceil(total/size));
  const pageNumbers = [...new Set([1,2,3,page-1,page,page+1,maxPage])].filter(n=>n>=1 && n<=maxPage).sort((a,b)=>a-b);
  function commitSearch(value:string) {
    clearTimeout(searchTimer.current);
    if(value.trim()!==search)setSearch(value.trim());
  }
  return <section className="console-records"><header className="console-records-heading"><h1>研究记录</h1>
    <Button size="sm" variant="ghost" onClick={()=>setEditor({type:"newFolder"})}><FolderPlus/>{t("foldNew")}</Button>
  </header>
    <form className="console-record-filters" onSubmit={ev=>{ev.preventDefault();commitSearch(draft);}}>
      <InputGroup><InputGroupAddon><MagnifyingGlass/></InputGroupAddon>
        <InputGroupInput aria-label={t("searchRecords")} placeholder="搜索研究名称、备注或表达式" value={draft}
          onChange={ev=>{const text=ev.target.value;setDraft(text);clearTimeout(searchTimer.current);
            if(!(ev.nativeEvent as InputEvent).isComposing)searchTimer.current=setTimeout(()=>commitSearch(text),300);}}
          onCompositionEnd={ev=>{const text=ev.currentTarget.value;clearTimeout(searchTimer.current);searchTimer.current=setTimeout(()=>commitSearch(text),300);}}/>
      </InputGroup>
      <Choice label="研究类型" value={kind} onChange={v=>change("kind",v)} options={[{value:"all",label:"全部类型"},{value:"factor_evaluation",label:"因子评估"},{value:"strategy_backtest",label:"策略回测"}]}/>
      <DropdownMenu>
      <DropdownMenuTrigger render={<Button type="button" variant="outline" aria-label={t("folder")}/>}>
        <FolderIcon/>{selected?folderDisplayName({id:selected.folder_id,name:selected.name}):t("allFolders")}<CaretDown/>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start">
        <DropdownMenuItem onClick={()=>setFolder("")}>{t("allFolders")}</DropdownMenuItem>
        {folders.map(f=>{
          const label=folderDisplayName({id:f.folder_id,name:f.name});
          return <DropdownMenuGroup key={f.folder_id} className="flex items-center">
            <DropdownMenuItem className="flex-1" onClick={()=>setFolder(f.folder_id)}>{label}</DropdownMenuItem>
            {f.kind==="regular" && <DropdownMenuSub><DropdownMenuSubTrigger openOnHover={false}
              className="size-8 shrink-0 justify-center p-0 [&>svg:last-child]:hidden" aria-label={folderText("folderRowActions",{name:label})}>
              <DotsThree aria-hidden="true"/></DropdownMenuSubTrigger><DropdownMenuSubContent>
              <DropdownMenuItem onClick={()=>setEditor({type:"folder",folder:f})}>{folderText("renameFolder")}</DropdownMenuItem>
              <DropdownMenuItem variant="destructive" onClick={()=>setEditor({type:"folder",folder:f,remove:true})}>{t("deleteFolder")}</DropdownMenuItem>
            </DropdownMenuSubContent></DropdownMenuSub>}
          </DropdownMenuGroup>;
        })}
        {loadFolders && <DropdownMenuItem onClick={loadFolders}>{t("moreFolders")}</DropdownMenuItem>}
      </DropdownMenuContent></DropdownMenu>
      <Choice label={t("sortRecords")} value={sort} options={sorted} onChange={v=>change("sort",v)} prefix={<><SortDescending/>排序 · </>}/>
      {ranking==="mean_daily_rank_ic" && <Choice label="预测周期" value={horizon} options={[1,5,20].map(h=>({value:String(h),label:h+" 日"}))}
        onChange={v=>change("horizon",v)}/>}
    </form>
    {folderQuery.isError && <p role="alert">{t("error")} <Button variant="ghost" onClick={()=>void folderQuery.refetch()}>{t("retry")}</Button></p>}
    {records.isPending?<p role="status">{t("loading")}</p>:records.isError?<p role="alert">{t("recordError")}
      <Button variant="ghost" onClick={()=>{token.current=null;void records.refetch();}}>{t("retry")}</Button></p>:rows.length?
    <Table scrollLabel={t("records")}><TableHeader><TableRow>{["研究名称","研究类型","文件夹","研究区间","结果摘要","状态","创建日期",""]
      .map(col=><TableHead key={col}>{col||<span className="sr-only">操作</span>}</TableHead>)}</TableRow></TableHeader>
      <TableBody>{rows.map(row=>{
        const isFactor=row.kind==="factor_evaluation";
        const score=row.metrics?.find(m=>isFactor ? m.key.id==="mean_daily_rank_ic" && m.key.horizon_sessions===Number(horizon) : m.key.id==="total_return");
        const period=row.period?{from:row.period.decision_from,to:row.period.decision_to}:score?.key.period;
        const link=row.result_ref?new URLSearchParams({report:row.result_ref}):new URLSearchParams({experiment:row.experiment_id});
        if(ranking==="mean_daily_rank_ic")link.set("horizon",horizon);
        return <TableRow key={row.experiment_id}><TableCell><Link to={"/research?"+link}>{row.name || row.experiment_id}</Link></TableCell>
          <TableCell>{row.kind ? isFactor?"因子评估":"策略回测" : "—"}</TableCell><TableCell>{options.find(f=>f.value===row.folder_id)?.label??"—"}</TableCell>
          <TableCell>{period?period.from+" – "+period.to:"—"}</TableCell><TableCell>{score?.value==null?"—":isFactor ?
            "Rank IC  "+(score.value>0?"+":"")+score.value.toFixed(3):"累计收益  "+score.value.toLocaleString("zh-CN",{style:"percent",minimumFractionDigits:2,maximumFractionDigits:2,signDisplay:"exceptZero"})}</TableCell>
          <TableCell>{row.state==="succeeded"?"已完成":t(`experimentState.${row.state}`)}</TableCell><TableCell>{row.created_at?.slice(0,10)??"—"}</TableCell>
          <TableCell>{row.kind && <Button variant="ghost" size="icon-xs" aria-label={row.name+" · "+t("organize")} onClick={()=>setEditor({type:"record",row})}><DotsThree/></Button>}</TableCell>
        </TableRow>;
      })}</TableBody></Table>:<p>{t("recordEmpty")}</p>}
    {records.isSuccess && <Pagination className="console-record-pages" aria-label="研究记录分页">
      <span className="text-muted-foreground">{total ? "第 "+((page-1)*size+1)+"–"+Math.min(page*size,total)+" 条，共 "+total+" 条" : "共 0 条"}</span>
      <Choice label="每页条数" value={String(size)} options={[10,25,50].map(n=>({value:String(n),label:"每页 "+n+" 条"}))} onChange={v=>change("size",v)}/>
      <Button variant="outline" disabled={page<=1} onClick={()=>change("page",String(page-1))}>上一页</Button>
      <PaginationContent>{pageNumbers.map((n,i)=><Fragment key={n}>
        {i>0 && n>pageNumbers[i-1]+1 && <PaginationItem><PaginationEllipsis/></PaginationItem>}
        <PaginationItem><Button type="button" variant={n===page?"secondary":"ghost"} size="icon-sm" aria-label={"第 "+n+" 页"}
          aria-current={n===page?"page":undefined} onClick={()=>change("page",String(n))}>{n}</Button></PaginationItem>
      </Fragment>)}</PaginationContent>
      <Button variant="outline" disabled={page>=maxPage} onClick={()=>change("page",String(page+1))}>下一页</Button>
      {maxPage<=150 ? <Choice label="选择页码" value={String(page)} options={Array.from({length:maxPage},(_,i)=>({value:String(i+1),label:"跳至 "+(i+1)+" 页"}))}
        onChange={v=>change("page",v)}/> : <form key={page} onSubmit={event=>{event.preventDefault();const n=Number(new FormData(event.currentTarget).get("page"));
          if(Number.isInteger(n)&&n>=1&&n<=maxPage)change("page",String(n));}}>
        <Input className="w-20" aria-label="跳转到页码" type="number" name="page" min={1} max={maxPage} defaultValue={page}/></form>}
    </Pagination>}
    {editor && <Organize editor={editor} folders={options} close={()=>setEditor(null)} loadMore={loadFolders} onSaved={async deleted=>{
      await refresh();if(deleted && editor.type==="folder" && editor.folder.folder_id===folder)setFolder("");
    }}/>}
  </section>;
}
