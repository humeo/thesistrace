import type {ReactNode} from "react";
import {Select,SelectContent,SelectItem,SelectTrigger,SelectValue} from "../components/ui/select";

type Options=Array<{value:string;label:string}>;

export function ConsoleSelect({label,value,options,onChange,prefix}:{prefix?:ReactNode;label:string;value:string;options:Options;onChange:(value:string)=>void}){
  return <Select value={value} onValueChange={v=>{if(v!==null)onChange(v);}}>
    <SelectTrigger aria-label={label}><SelectValue>{prefix}{options.find(o=>o.value===value)?.label??value}</SelectValue></SelectTrigger>
    <SelectContent className="console-choice-popup">{options.map(o=><SelectItem key={o.value} value={o.value}>{o.label}</SelectItem>)}</SelectContent>
  </Select>;
}
