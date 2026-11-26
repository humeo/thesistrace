import {z} from "zod";
import {presentationInput} from "../src/research/presentation-schema.ts";
import {originatingInput} from "./chat-authorization.mjs";

const readTools=new Set(["read_result","get_experiment","list_experiments","get_forward_test","get_research_batch","lookup_catalog","read_evidence"]);
const invalid=text=>({output:[{type:"text",text}],isError:true});

// Use only source identifiers actually returned by a completed read in this conversation.
function researchSources(value,wanted,found){
  if(!value||typeof value!=="object")return;
  const ref=value.result_ref;
  if(wanted.has(ref)&&!found.has(ref))found.set(ref,{title:String(value.name||"研究报告").slice(0,200),url:"/research?"+new URLSearchParams({report:ref})});
  for(const key of ["url","href"]){
    const address=value[key];
    if(!wanted.has(address)||found.has(address))continue;
    try {
      const url=new URL(address);
      if(["https:","http:"].includes(url.protocol)&&!url.username&&!url.password)
        found.set(address,{title:String(value.title||value.name||url.hostname).slice(0,200),url:url.href});
    }catch{}
  }
  for(const nested of Object.values(value))if(nested&&typeof nested==="object")researchSources(nested,wanted,found);
}

async function selectedSources(api,context,keys){
  const wanted=new Set(keys),found=new Map();
  let cursor;
  do{
    const page=await api.commit(tx=>tx.scanEntries({conversationId:api.conversationId,order:"descending"},32,cursor),context);
    for(const entry of page.items){
      if(entry.kind!=="pi.tool-result")continue;
      for(const record of entry.model??[]){
        if(record.role!=="toolResult"||record.isError||!readTools.has(record.toolName))continue;
        for(const part of record.content){
          if(part.type!=="text")continue;
          let parsed;
          try{parsed=JSON.parse(part.text);}catch{continue;}
          researchSources(parsed,wanted,found);
        }
      }
      if(found.size===wanted.size)break;
    }
    cursor=page.next;
  }while(cursor&&found.size!==wanted.size);
  return found.size===wanted.size?[...wanted].map(key=>found.get(key)):null;
}

export function presentFindings(workspace){
  return {name:"present_findings",replay:"safe",
    description:"Present a structured research conclusion, comparison or source list in the chat. Use ordinary text for conversational replies. Each source must be an exact URL or result_ref from a successful research tool response. Supply equal-width table rows, and avoid repeating the resulting card in your reply.",
    parameters:z.toJSONSchema(presentationInput,{target:"draft-7"}),
    async execute(args,api,context){
      const parsed=presentationInput.safeParse(args);
      if(!parsed.success)return invalid("The supplied fields do not match the presentation schema.");
      const {summary,comparison,sources}=parsed.data;
      if(!summary&&!comparison&&!sources)return invalid("Choose a summary, comparison or sources to present.");
      if(comparison?.rows.some(row=>row.length!==comparison.columns.length))return invalid("Each row must match the number of columns.");
      await originatingInput(workspace,api,context);
      const items=sources&&await selectedSources(api,context,sources);
      if(sources&&!items)return invalid("Read the cited sources first. Use the exact result_ref or URL from their tool output.");
      return {output:[{type:"text",text:"Research findings are displayed in the conversation."}],
        details:{...(summary&&{summary}),...(comparison&&{comparison}),...(items&&{sources:{items}})}};
    }};
}

export function findingsSpec({summary,comparison,sources}){
  const elements={},children=[];
  for(const [key,type,props] of [["summary","ResultSummary",summary],["comparison","ComparisonTable",comparison],["sources","SourceList",sources]]){
    if(props){elements[key]={type,props,children:[]};children.push(key);}
  }
  return {root:"findings",elements:{findings:{type:"Findings",props:{},children},...elements}};
}
