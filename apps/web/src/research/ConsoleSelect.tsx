import {Select,SelectContent,SelectItem,SelectTrigger,SelectValue} from "../components/ui/select";

type Options=Array<{value:string;label:string}>;

export function ConsoleSelect({label,value,options,onChange}:{label:string;value:string;options:Options;onChange:(value:string)=>void}){
  return <Select value={value} onValueChange={v=>{if(v!==null)onChange(v);}}>
    <SelectTrigger aria-label={label}><SelectValue>{options.find(o=>o.value===value)?.label??value}</SelectValue></SelectTrigger>
    <SelectContent>{options.map(o=><SelectItem key={o.value} value={o.value}>{o.label}</SelectItem>)}</SelectContent>
  </Select>;
}
