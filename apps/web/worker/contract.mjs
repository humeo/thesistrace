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
