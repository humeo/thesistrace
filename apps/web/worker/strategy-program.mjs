import {parser} from "@lezer/python";
import {ResearchError} from "./errors.mjs";

function parametersAccept(params,arity){
  let min=0,max=0,keywordOnly=false,group=[];
  function parameter(){
    if(!group.length)return true;
    const marker=group[0];
    if(marker==="/")return true;
    if(marker==="*" || marker==="**"){
      keywordOnly=true;
      if(marker==="*" && group.includes("VariableName"))max=Infinity;
      return true;
    }
    const optional=group.includes("AssignOp");
    if(keywordOnly)return optional;
    if(!optional)min++;
    max++;
    return true;
  }
  for(let part=params.firstChild;part;part=part.nextSibling){
    if(["(",")","Comment"].includes(part.name))continue;
    if(part.name!==","){group.push(part.name);continue;}
    if(!parameter())return false;
    group=[];
  }
  return parameter() && min<=arity && arity<=max;
}

function check(program,location,requiresDecision){
  if(program?.source===undefined)return;
  const source=program.source,tree=parser.parse(source);
  const text=node=>source.slice(node.from,node.to);
  const reject=message=>{throw new ResearchError("INVALID_PLAN",message,"/plan/task/strategy/policy/"+location+"/source");};
  tree.iterate({enter(node){if(node.type.isError)reject("Invalid Python syntax");}});
  const bound=new Map();
  let dynamic=false;
  const literals=new Set(["String","Number","Boolean","ArrayExpression","DictionaryExpression","TupleExpression","SetExpression"]);
  for(let node=tree.topNode.firstChild;node;node=node.nextSibling){
    const def=node.name==="DecoratedStatement"?node.getChild("FunctionDefinition"):node;
    if(def?.name==="FunctionDefinition"){
      const name=text(def.getChild("VariableName"));
      bound.set(name,node===def?def.getChild("ParamList"):null);
    }else if(node.name==="AssignStatement" && node.firstChild?.name==="VariableName"){
      const expression=node.lastChild;
      const params=expression.name==="VariableName"?bound.get(text(expression)):
        expression.name==="LambdaExpression"?expression.getChild("ParamList"):
        expression.name==="None"?"absent":literals.has(expression.name)?"nonfunction":null;
      bound.set(text(node.firstChild),params??null);
    }else if(node.name==="ImportStatement"){
      for(let part=node.firstChild;part;part=part.nextSibling){
        if(part.name==="VariableName" && ["decide","compute"].includes(text(part)))bound.set(text(part),null);
        if(part.name==="*")dynamic=true;
      }
    }else if(["IfStatement","TryStatement","ForStatement","WithStatement","MatchStatement"].includes(node.name) ||
      (node.name==="ExpressionStatement" && !literals.has(node.firstChild?.name) && node.firstChild?.name!=="None")){
      // Module initialization can bind an entry dynamically. The actual guest checks its value.
      dynamic=true;
    }
  }
  const available=name=>bound.has(name) && bound.get(name)!=="absent";
  if(!dynamic && !available("decide") && (requiresDecision || !available("compute")))
    reject(requiresDecision?"Framework modules require decide":"Define compute or decide");
  for(const [name,arity] of [["compute",2],["decide",3]]){
    const params=bound.get(name);
    if(params==="nonfunction")reject("Python entry point must be a function: "+name);
    if(params && params!=="absent" && !parametersAccept(params,arity))reject("Python entry point has the wrong signature: "+name);
  }
}

export function validateStrategyPrograms(policy){
  check(policy.program,"program",false);
  for(const [slot,module] of Object.entries(policy.modules??{}))
    check(module.program,"modules/"+slot+"/program",true);
}
