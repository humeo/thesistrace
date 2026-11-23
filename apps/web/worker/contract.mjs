import {Validator} from "@cfworker/json-schema";
import { CfWorkerJsonSchemaValidator } from "@modelcontextprotocol/sdk/validation/cfworker";
import contract from "../../core/src/thesistrace/research-api.schema.json" with { type: "json" };
import { ResearchError } from "./errors.mjs";

// Keep tools/list within the caller's context budget. A fragment only needs definitions it references.
function standalone(root) {
  const definitions = {};
  function visit(node) {
    if (!node || typeof node !== "object") return;
    if (node.$ref) {
      const name = node.$ref.slice("#/$defs/".length);
      if (!Object.hasOwn(definitions, name)) {
        definitions[name] = contract.$defs[name];
        visit(definitions[name]);
      }
    }
    Object.values(node).forEach(visit);
  }
  visit(root);
  return { ...root, $defs: definitions };
}

export const reportTableContracts=contract["x-table-contracts"];
const provider = new CfWorkerJsonSchemaValidator();
export function matchesSchema(schema,value) {
  return provider.getValidator(schema)(value).valid;
}
const detailedValidators=new WeakMap();
const pointerKey=key=>key.replaceAll("~","~0").replaceAll("/","~1");
function atPointer(root,pointer,defs){
  return pointer.split("/").slice(1).reduce((value,key)=>key==="$ref" && defs
    ? defs[value.$ref.split("/").at(-1)] : value?.[key.replaceAll("~1","/").replaceAll("~0","~")],root);
}

// The validator reports every failed union branch. Use the submitted discriminator or
// declared properties to keep diagnostics for the branch actually present in the request.
export function invalidField(schema,value,defs,path){
  if(!detailedValidators.has(schema))detailedValidators.set(schema,new Validator({...schema,$defs:defs},"2020-12",false));
  const result=detailedValidators.get(schema).validate(value);
  if(result.valid)return null;
  const ignored=[];
  for(const error of result.errors){
    if(ignored.some(prefix=>error.keywordLocation.startsWith(prefix)))continue;
    const {instanceLocation,keywordLocation,keyword}=error;
    const input=atPointer(value,instanceLocation);
    if(keyword==="oneOf" || keyword==="anyOf"){
      if(!input || typeof input!=="object")continue;
      const branches=atPointer(schema,keywordLocation,defs);
      let choices=branches.map((b,i)=>({i,fields:(b.$ref?defs[b.$ref.split("/").at(-1)]:b).properties??{}}));
      for(const [key,v] of Object.entries(input)){
        const matching=choices.filter(b=>b.fields[key]?.const===v);
        if(matching.length){choices=matching;continue;}
        const declared=choices.filter(b=>Object.hasOwn(b.fields,key));
        if(declared.length)choices=declared;
      }
      branches.forEach((_,i)=>{if(!choices.some(b=>b.i===i))ignored.push(keywordLocation+"/"+i+"/");});
      continue;
    }
    const pointer=path+instanceLocation.slice(1);
    if(keyword==="required" || keyword==="not"){
      const rule=atPointer(schema,keywordLocation,defs);
      const key=keyword==="required"?rule.find(k=>!Object.hasOwn(input,k)):rule.required?.find(k=>Object.hasOwn(input,k));
      if(key)return pointer+"/"+pointerKey(key);
    }
    if(keyword==="additionalProperties"){
      const parent=atPointer(schema,keywordLocation.slice(0,keywordLocation.lastIndexOf("/")),defs);
      const key=Object.keys(input).find(k=>!Object.hasOwn(parent.properties??{},k));
      if(key!==undefined){
        const extra=pointer+"/"+pointerKey(key);
        return extra.length<=1024?extra:pointer;
      }
    }
    if(["type","const","enum","pattern","format","minimum","maximum","minLength","maxLength","minItems","maxItems","uniqueItems"].includes(keyword))return pointer;
  }
  return path;
}
const tools = new Map();
const draftValidators=new Map();
const ownerValidators=new Map();

export function validateOwnerCommand(operation,input) {
  if(!ownerValidators.has(operation)){
    const contractEntry=contract["x-acceptance"].owner_rest_only[operation];
    ownerValidators.set(operation,provider.getValidator(standalone(contractEntry.inputSchema)));
  }
  if(!ownerValidators.get(operation)(input).valid)
    throw new ResearchError("INVALID_INPUT","Input does not satisfy the "+operation+" contract");
  return input;
}

export function validDraftFields(name,value) {
  if (!draftValidators.has(name)) {
    function partial(node) {
      if (Array.isArray(node)) return node.map(partial);
      if (!node || typeof node!=="object") return node;
      return Object.fromEntries(Object.entries(node).filter(([key])=>key!=="required")
        .map(([key,item])=>[key==="oneOf" ? "anyOf" : key,partial(item)]));
    }
    draftValidators.set(name,provider.getValidator(partial(standalone({$ref:"#/$defs/"+name}))));
  }
  return draftValidators.get(name)(value).valid;
}
export function toolContract(name) {
  if (!tools.has(name)) {
    const source = contract["x-tools"][name];
    const inputSchema = standalone(source.inputSchema);
    tools.set(name, {
      descriptor: { name, description: source.description, inputSchema, outputSchema: standalone(source.outputSchema) },
      validate: provider.getValidator(inputSchema),
    });
  }
  return tools.get(name);
}

export function validateResponse(name, value) {
  const tool = toolContract(name);
  tool.validateOutput ??= provider.getValidator(tool.descriptor.outputSchema);
  return tool.validateOutput(value).valid;
}

export function validateInput(name, value) {
  const result = toolContract(name).validate(value);
  if (!result.valid) throw new ResearchError("INVALID_INPUT", "Input does not satisfy the " + name + " contract");
  return value;
}
