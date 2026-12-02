import { csvParseRows } from "d3-dsv";
import { Table, TableHeader, TableHead, TableBody, TableRow, TableCell } from "../components/ui/table";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Button } from "../components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "../components/ui/dialog";
import { ConsoleIcon } from "./ConsoleIcon";
import { materialUrl, type DraftFile, type Material } from "./chat-draft";
function FilePreview({material}:{material:Material}) {
  const result = useQuery({queryKey:["chat-material",material.id], queryFn:async({signal})=>{
    const response = await fetch(materialUrl(material.id),{signal});
    if (!response.ok) throw new Error("preview");
    return response.text();
  }});
  if (result.isError) return <Button onClick={()=>void result.refetch()}>重新读取文件</Button>;
  if (material.type==="text/csv" && result.data) {
    const [headers=[],...rows]=csvParseRows(result.data);
    return <div className="console-file-preview"><Table aria-label={material.name}><TableHeader><TableRow>
      {headers.map((cell,i)=><TableHead key={i}>{cell}</TableHead>)}</TableRow></TableHeader>
      <TableBody>{rows.slice(0,100).map((row,i)=><TableRow key={i}>{row.map((cell,j)=><TableCell key={j}>{cell}</TableCell>)}</TableRow>)}</TableBody></Table>
      {rows.length>100 && <small>共 {rows.length} 行，预览前 100 行</small>}</div>;
  }
  return <pre className="console-file-preview">{result.data ?? "正在读取文件…"}</pre>;
}
export function ChatMaterials({items,remove,retry}:{items:DraftFile[];remove?:(id:string)=>void;retry?:(item:DraftFile)=>void}) {
  const [preview,setPreview] = useState<Material|null>(null);
  if (!items.length) return null;
  return <div className="console-materials">{items.map(item=>{
    const material=item.material, isImage=material?.type.startsWith("image/");
    const category=isImage ? "图片" : item.name.split(".").pop()?.toUpperCase();
    return <div className="console-material" key={item.key}>
      <Button variant="ghost" className="console-material-open" aria-label={"预览 "+item.name} disabled={!material || item.removing}
        onClick={()=>setPreview(material!)}>
        {isImage ? <img src={materialUrl(material!.id)} alt=""/> : <span className="console-file-type"><ConsoleIcon name="document"/></span>}
        <span><strong>{item.name}</strong><small>{material ? category+" · "+Math.max(.1,Math.round(material.size/102.4)/10)+" KB" : item.error || (item.progress!=null ? "上传中 · "+item.progress+"%" : "正在上传…")}</small></span>
      </Button>
      {item.error && retry && <Button variant="ghost" size="xs" onClick={()=>retry(item)}>重试</Button>}
      {remove && <Button variant="ghost" size="icon-xs" aria-label={"移除 "+item.name} disabled={item.removing} onClick={()=>remove(item.key)}><ConsoleIcon name="close"/></Button>}
    </div>;
  })}
    {preview && <Dialog open onOpenChange={open=>{if (!open) setPreview(null);}}><DialogContent closeLabel="关闭预览">
      <DialogTitle>{preview.name}</DialogTitle>{preview.type.startsWith("image/") ? <img className="console-image-preview" alt={preview.name} src={materialUrl(preview.id)}/> : <FilePreview material={preview}/>}
    </DialogContent></Dialog>}
  </div>;
}
export const materialItems = (materials:Material[]) => materials.map(material=>({key:material.id,name:material.name,material}));
