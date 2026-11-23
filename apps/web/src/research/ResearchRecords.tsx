import {useRef,useState} from "react";
import {useInfiniteQuery,useMutation,useQueryClient} from "@tanstack/react-query";
import {Button} from "../components/ui/button";
import {DotsThree} from "@phosphor-icons/react";
import {DropdownMenu,DropdownMenuContent,DropdownMenuGroup,DropdownMenuItem,DropdownMenuSub,DropdownMenuSubContent,
  DropdownMenuSubTrigger,DropdownMenuTrigger} from "../components/ui/dropdown-menu";
import {Dialog,DialogContent,DialogTitle} from "../components/ui/dialog";
import {Input} from "../components/ui/input";
import {Textarea} from "../components/ui/textarea";
import {Select,SelectContent,SelectItem,SelectTrigger,SelectValue} from "../components/ui/select";
import {Table,TableBody,TableCell,TableHead,TableHeader,TableRow} from "../components/ui/table";
import {useTranslation} from "../i18n";
import {folderDisplayName} from "./folders";
import type {ExperimentState} from "./ExperimentSummary";
import {request,RequestFailure} from "./workspace-request";

type Folder={folder_id:string;name:string;kind:"regular"|"default"|"batch_system"};
type Row={experiment_id:string;state:ExperimentState;name:string;hypothesis:string|null;kind?:string;folder_id:string;
  result_ref:string|null;period?:{decision_from:string;decision_to:string};
  metrics?:{value:number;key:{period:{from:string;to:string}}}[]};
type Page<T>={items:T[];next_cursor:string|null};
type Editor={type:"record";row:Row}|{type:"newFolder"}|{type:"folder";folder:Folder;remove?:boolean};
type Options=Array<{value:string;label:string}>;

function Choice({label,value,options,onChange}:{label:string;value:string;options:Options;onChange:(value:string)=>void}){
  return <Select value={value} onValueChange={v=>{if(v!==null)onChange(v);}}>
    <SelectTrigger aria-label={label}><SelectValue>{options.find(o=>o.value===value)?.label??value}</SelectValue></SelectTrigger>
    <SelectContent>{options.map(o=><SelectItem key={o.value} value={o.value}>{o.label}</SelectItem>)}</SelectContent>
  </Select>;
}

function Organize({editor,folders,close,onSaved,loadMore}:{editor:Editor;folders:Options;close:()=>void;
  onSaved:(deleted:boolean)=>Promise<void>;loadMore?:()=>void}) {
  const {t}=useTranslation("projects");
  const row=editor.type==="record"?editor.row:null;
  const folder=editor.type==="folder"?editor.folder:null;
  const [name,setName]=useState(row?.name??folder?.name??"");
  const [note,setNote]=useState(row?.hypothesis??"");
  const [folderId,setFolderId]=useState(row?.folder_id??"folder_default");
  const [confirm,setConfirm]=useState(editor.type==="folder" && !!editor.remove);
  const fields=row?{...(name.trim()!==row.name && {name:name.trim()}),...(note!==(row.hypothesis??"") && {hypothesis:note||null}),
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
  const [folder,setFolder]=useState("");
  const [draft,setDraft]=useState("");
  const [search,setSearch]=useState("");
  const [sort,setSort]=useState("created_at");
  const [horizon,setHorizon]=useState("5");
  const folderQuery=useInfiniteQuery({queryKey:["research-folders"],initialPageParam:null as string|null,
    queryFn:({pageParam,signal})=>request<Page<Folder>>("/api/research-folders?"+new URLSearchParams({limit:"100",...(pageParam&&{cursor:pageParam})}),signal),
    getNextPageParam:p=>p.next_cursor});
  const folders=folderQuery.data?.pages.flatMap(p=>p.items)??[];
  const options=folders.map(f=>({value:f.folder_id,label:folderDisplayName({id:f.folder_id,name:f.name})}));
  const selected=folders.find(f=>f.folder_id===folder);
  const records=useInfiniteQuery({queryKey:["experiments",search,folder,sort,horizon],initialPageParam:null as string|null,
    queryFn:({pageParam,signal})=>{
      const q=new URLSearchParams({limit:sort==="metric"?"10":"20",filters:JSON.stringify({...(search&&{q:search}),...(folder&&{folder_id:folder})})});
      for(const field of ["name","folder_id","kind","hypothesis","result_ref","period",...(sort==="metric"?["metrics"]:[])])q.append("select",field);
      if(sort==="metric")q.set("metric",JSON.stringify({key:{id:"mean_daily_rank_ic",version:"1",horizon_sessions:Number(horizon)}}));
      if(pageParam)q.set("cursor",pageParam);
      return request<Page<Row>>("/api/experiments?"+q,signal);
    },getNextPageParam:p=>p.next_cursor});
  async function refresh(){
    await Promise.all([client.invalidateQueries({queryKey:["research-folders"]}),client.invalidateQueries({queryKey:["experiments"]})]);
  }
  const loadFolders=folderQuery.hasNextPage?()=>void folderQuery.fetchNextPage():undefined;
  const sorted=[{value:"created_at",label:t("newest")},{value:"metric",label:t("rankIC")}];
  const rows=records.data?.pages.flatMap(p=>p.items)??[];
  return <section className="space-y-4"><h1 className="text-xl">{t("records")}</h1>
    <form className="flex flex-wrap items-center gap-2" onSubmit={ev=>{ev.preventDefault();setSearch(draft.trim());}}>
      <Input className="w-72" aria-label={t("searchRecords")} placeholder={t("searchRecords")} value={draft} onChange={ev=>setDraft(ev.target.value)}/>
      <Button type="submit" variant="outline">{t("searchAction")}</Button>
      <Choice label={t("sortRecords")} value={sort} options={sorted} onChange={setSort}/>
      {sort==="metric" && <label className="flex items-center gap-2 text-sm">{t("horizon")}
        <Input className="w-20" type="number" min={1} value={horizon} onChange={ev=>{
          const v=ev.target.value;if(Number.isSafeInteger(Number(v))&&Number(v)>0)setHorizon(v);
        }}/></label>}
    </form>
    <div className="flex flex-wrap gap-2"><DropdownMenu>
      <DropdownMenuTrigger render={<Button variant="outline" aria-label={t("folder")}/>}>
        {selected?folderDisplayName({id:selected.folder_id,name:selected.name}):t("allFolders")}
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
      </DropdownMenuContent>
    </DropdownMenu>
      {loadFolders && <Button variant="ghost" onClick={loadFolders}>{t("moreFolders")}</Button>}
      <Button variant="ghost" onClick={()=>setEditor({type:"newFolder"})}>{t("foldNew")}</Button>
    </div>
    {folderQuery.isError && <p role="alert">{t("error")} <Button variant="ghost" onClick={()=>void folderQuery.refetch()}>{t("retry")}</Button></p>}
    {records.isPending?<p role="status">{t("loading")}</p>:records.isError?<p role="alert">{t("recordError")}
      <Button variant="ghost" onClick={()=>void records.refetch()}>{t("retry")}</Button></p>:rows.length?
    <Table scrollLabel={t("records")}><TableHeader><TableRow><TableHead>{t("experiment")}</TableHead><TableHead>{t("period")}</TableHead>
      {sort==="metric" && <TableHead>{t("rankIC")}</TableHead>}<TableHead>{t("folder")}</TableHead>
      <TableHead><span className="sr-only">{t("organize")}</span></TableHead></TableRow></TableHeader>
      <TableBody>{rows.map(row=>{
        const score=row.metrics?.[0];
        const period=score?.key.period??(row.period&&{from:row.period.decision_from,to:row.period.decision_to});
        const link=row.result_ref?new URLSearchParams({report:row.result_ref}):new URLSearchParams({experiment:row.experiment_id});
        if(score){link.set("metric","mean_daily_rank_ic");link.set("horizon",horizon);}
        return <TableRow key={row.experiment_id}><TableCell><a href={"/research?"+link}>
          {row.name}</a><div className="text-xs text-muted-foreground">{row.experiment_id}</div></TableCell>
          <TableCell>{period?period.from+" – "+period.to:"—"}</TableCell>{sort==="metric" && <TableCell>{score?.value}</TableCell>}
          <TableCell>{options.find(f=>f.value===row.folder_id)?.label??row.folder_id}</TableCell>
          <TableCell>{row.kind && <Button variant="ghost" size="sm" onClick={()=>setEditor({type:"record",row})}>{t("organize")}</Button>}</TableCell>
        </TableRow>;
      })}</TableBody></Table>:<p>{t("recordEmpty")}</p>}
    {records.hasNextPage && <Button variant="outline" disabled={records.isFetchingNextPage} onClick={()=>void records.fetchNextPage()}>{t("moreRecords")}</Button>}
    {editor && <Organize editor={editor} folders={options} close={()=>setEditor(null)} loadMore={loadFolders} onSaved={async deleted=>{
      await refresh();if(deleted && editor.type==="folder" && editor.folder.folder_id===folder)setFolder("");
    }}/>}
  </section>;
}
