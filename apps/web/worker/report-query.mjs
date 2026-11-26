import {z} from "zod/v3";
import {ResearchError} from "./errors.mjs";

const day=z.string().date();
const instant=z.string().datetime({offset:true});
const invalid=(message,path)=>new ResearchError("INVALID_INPUT",message,path);
function unit(value,column,op){
  const path="/where/"+column.name;
  if(value===null && column.nullable && op!=="range")return null;
  if(column.type==="integer" && Number.isInteger(value))return value;
  if(column.type==="number" && Number.isFinite(value))return value;
  if(column.type==="boolean" && typeof value==="boolean")return value;
  if(column.type==="date" && day.safeParse(value).success)return value;
  if(column.type==="timestamp" && instant.safeParse(value).success){
    const second=new Date(value).toISOString().slice(0,19);
    return second+((/\.(\d+)/.exec(value)?.[1]??"").replace(/0+$/,""));
  }
  if(["string","decimal"].includes(column.type) && typeof value==="string")return value;
  throw invalid("Filter value has the wrong type",path);
}

export function tableQuery(table,query) {
  const schema=new Map(table.columns.map(c=>[c.name,c]));
  const selected=query.select??table.default_select;
  const columns=selected.map((name,index)=>{
    if(!schema.has(name))throw invalid("Unknown column","/select/"+index);
    return schema.get(name);
  });
  const filters=Object.entries(query.where??{}).map(([name,predicate])=>{
    const column=schema.get(name);
    const op=predicate && typeof predicate==="object"?(Object.hasOwn(predicate,"in")?"in":"range"):"eq";
    if(!column?.filter_ops.includes(op))throw invalid("Unsupported column predicate","/where/"+name);
    const normalize=value=>unit(value,column,op);
    const values=op==="eq"?[normalize(predicate)]:op==="in"?predicate.in.map(normalize):[];
    const lo=op==="range" && Object.hasOwn(predicate,"gte")?normalize(predicate.gte):undefined;
    const hi=op==="range" && Object.hasOwn(predicate,"lte")?normalize(predicate.lte):undefined;
    if(lo!==undefined && hi!==undefined && lo>hi)throw invalid("Range boundaries are reversed","/where/"+name);
    return {name,op,values,lo,hi,normalize};
  });
  function matches(row){
    return filters.every(({name,op,values,lo,hi,normalize})=>{
      const value=row[name]==null?null:normalize(row[name]);
      if(op!=="range")return values.includes(value);
      return value!==null && (lo===undefined || lo<=value) && (hi===undefined || value<=hi);
    });
  }
  function overlaps(bounds){
    return filters.every(({name,op,values,lo,hi,normalize})=>{
      const range=bounds?.[name];
      if(!range)return true;
      const low=range.min==null?null:normalize(range.min),high=range.max==null?null:normalize(range.max);
      if(op!=="range")return values.some(v=>v===null?range.nulls:low!==null && low<=v && v<=high);
      return high!==null && (lo===undefined || lo<=high) && (hi===undefined || hi>=low);
    });
  }
  function project(row){
    const values={};
    for(const name of selected){
      if(!Object.hasOwn(row.values,name))throw new ResearchError("TEMPORARILY_UNAVAILABLE","A published column is missing");
      values[name]=row.values[name];
    }
    return {...row,values};
  }
  return {columns,selected,matches,overlaps,project};
}
