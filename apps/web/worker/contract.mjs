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

const provider = new CfWorkerJsonSchemaValidator();
export function matchesSchema(schema,value) {
  return provider.getValidator(schema)(value).valid;
}
// For a rejected request, ask the same validator about the field supplied in each union.
const fieldValidators=new WeakMap();
export function invalidField(schema,value,defs,path="") {
  if(schema.$ref)return invalidField(defs[schema.$ref.split("/").at(-1)],value,defs,path);
  if(!fieldValidators.has(schema))fieldValidators.set(schema,provider.getValidator({...schema,$defs:defs}));
  if(fieldValidators.get(schema)(value).valid)return null;
  if(value && typeof value==="object" && !Array.isArray(value)){
    const union=schema.oneOf??schema.anyOf;
    if(union){
      const branches=union.map(b=>b.$ref?defs[b.$ref.split("/").at(-1)]:b);
      const keys=Object.keys(value);
      const score=branch=>keys.reduce((n,key)=>{
        const field=branch.properties?.[key];
        if(!field)return n;
        if(field.const!==undefined)return n+(value[key]===field.const?100:-100);
        return n+1;
      },0);
      const selected=branches.toSorted((a,b)=>score(b)-score(a))[0];
      return invalidField(selected,value,defs,path)??path;
    }
    for(const key of schema.required??[])if(!Object.hasOwn(value,key))return path+"/"+key;
    for(const [key,child] of Object.entries(schema.properties??{})){
      if(!Object.hasOwn(value,key))continue;
      const issue=invalidField(child,value[key],defs,path+"/"+key);
      if(issue!==null)return issue;
    }
    if(schema.additionalProperties===false){
      const key=Object.keys(value).find(key=>!Object.hasOwn(schema.properties??{},key));
      if(key && /^[a-zA-Z0-9_]{1,128}$/.test(key))return path+"/"+key;
    }
  }
  if(Array.isArray(value) && schema.items && (!schema.maxItems || value.length<=schema.maxItems)){
    for(const [i,entry] of value.entries()){
      const issue=invalidField(schema.items,entry,defs,path+"/"+i);
      if(issue!==null)return issue;
    }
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
