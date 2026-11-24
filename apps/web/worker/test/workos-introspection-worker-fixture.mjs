import {createDelegateVerifier} from "../identity.mjs";

export default {
  async fetch(request,env){
    let stage;
    try{
      const verify=createDelegateVerifier(env);
      const actor=await verify(request.headers.get("Authorization"),value=>{stage=value;});
      return Response.json({subject:actor.subject,scopes:[...actor.scopes]});
    }catch(error){
      return Response.json({error:error.body?.error?.code??error.name,stage},{status:error.status??500});
    }
  },
};
