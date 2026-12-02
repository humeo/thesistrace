import { useRef, useSyncExternalStore } from "react";
import { toast } from "../components/ui/toast";
import { request } from "./workspace-request";

export type Material = {id:string; name:string; type:string; size:number};
export type DraftFile = {key:string; name:string; file?:File; material?:Material; progress?:number; error?:string; removing?:boolean};
export const materialUrl = (id:string) => "/api/workspace/chat-materials/" + encodeURIComponent(id);
type Draft = {text:string; files:DraftFile[]; saved?:boolean};
const uploads = new Map<string,XMLHttpRequest>();
const drafts = new Map<string,Draft>();
const listeners = new Set<() => void>();
const storageKey = (key:string) => "workspace.chat.draft." + key;

function read(key:string):Draft {
  let draft = drafts.get(key);
  if (draft) return draft;
  draft = {text:"",files:[]};
  try {
    const stored = JSON.parse(sessionStorage.getItem(storageKey(key)) || "null");
    if (typeof stored?.text === "string" && Array.isArray(stored.materials)) {
      draft = {text:stored.text,files:stored.materials.map((m:Material)=>({key:m.id,name:m.name,material:m}))};
    }
  } catch { /* In-memory drafts still work when browser storage is unavailable. */ }
  drafts.set(key,draft);
  return draft;
}

function change(key:string, apply:(draft:Draft)=>Draft) {
  const updated = apply(read(key));
  try {
    const materials = updated.files.flatMap(item=>item.material ? [item.material] : []);
    if (updated.text || materials.length) sessionStorage.setItem(storageKey(key),JSON.stringify({text:updated.text,materials}));
    else sessionStorage.removeItem(storageKey(key));
    updated.saved=true;
  } catch { updated.saved=false; }
  drafts.set(key,updated);
  listeners.forEach(listener=>listener());
}
function subscribe(listener:()=>void) {listeners.add(listener);return ()=>{listeners.delete(listener);};}

export function useChatDraft(key:string) {
  const draft = useSyncExternalStore(subscribe,()=>read(key));
  const initial=useRef(draft);
  const restored=(initial.current.text || initial.current.files.length) && draft===initial.current;
  const setText = (text:string | ((old:string)=>string)) => change(key,old=>({...old,text:typeof text==="string" ? text : text(old.text)}));
  function restore(text:string, materials:Material[] = []) {
    change(key,old=>({text:[text,old.text].filter(Boolean).join("\n"),files:[
      ...materials.map(m=>({key:crypto.randomUUID(),name:m.name,material:m})),...old.files]}));
  }
  function upload(file:File,id:string) {
    const xhr = new XMLHttpRequest();
    uploads.set(id,xhr);
    const update = (fields:Partial<DraftFile>)=>change(key,old=>({...old,files:old.files.map(f=>f.key===id ? {...f,...fields} : f)}));
    xhr.open("POST","/api/workspace/chat-materials?"+new URLSearchParams({name:file.name}));
    xhr.responseType="json";
    xhr.upload.onprogress=e=>{if(e.lengthComputable) update({progress:Math.round(e.loaded/e.total*100)});};
    xhr.onload=()=>{
      if(xhr.status===201 && xhr.response?.id) update({material:xhr.response,file:undefined,error:undefined});
      else update({error:xhr.status===413 ? "文件过大" : xhr.status===422 ? "文件格式不受支持" : "上传失败"});
    };
    xhr.onerror=()=>update({error:"上传失败"});
    xhr.onloadend=()=>uploads.delete(id);
    xhr.send(file);
  }
  function add(files:File[]) {
    const items = files.map(file=>({key:crypto.randomUUID(),name:file.name,file}));
    change(key,old=>({...old,files:[...old.files,...items]}));
    for (const item of items) void upload(item.file,item.key);
  }
  function retry(item:DraftFile) {
    if (!item.file || !item.error) return;
    change(key,old=>({...old,files:old.files.map(f=>f.key===item.key ? {...f,error:undefined} : f)}));
    void upload(item.file,item.key);
  }
  function clearSent(text:string, files:DraftFile[]) {
    const sent = new Set(files.map(item=>item.key));
    change(key,old=>({text:old.text.trim()===text ? "" : old.text, files:old.files.filter(item=>!sent.has(item.key))}));
  }
  async function remove(id:string) {
    const item = read(key).files.find(file=>file.key===id);
    if (!item || item.removing) return;
    if (item.material) {
      const markRemoving = (removing:boolean) => change(key,old=>({...old,
        files:old.files.map(file=>file.key===id ? {...file,removing} : file),
      }));
      markRemoving(true);
      try {
        await request<void>(materialUrl(item.material.id),undefined,"DELETE");
      } catch {
        markRemoving(false);
        toast.add({title:"未能移除材料，请重试",type:"error"});
        return;
      }
    } else {
      uploads.get(id)?.abort();
    }
    change(key,old=>({...old,files:old.files.filter(file=>file.key!==id)}));
  }
  return {...draft,restored,setText,restore,add,retry,remove,clearSent};
}
