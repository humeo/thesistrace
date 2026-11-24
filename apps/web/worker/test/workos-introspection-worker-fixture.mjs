import {exportJWK,generateKeyPair,SignJWT} from "jose";
import {createDelegateVerifier} from "../identity.mjs";

const issuer="https://workos-fixture.invalid";
const origin="https://workspace-fixture.invalid";
const subject="user_fixture";
const clientId="client_reader";

export default {
  async fetch(incoming){
    const redirect=new URL(incoming.url).pathname==="/redirected";
    const {privateKey,publicKey}=await generateKeyPair("RS256");
    const jwk={...await exportJWK(publicKey),alg:"RS256",kid:"fixture"};
    const token=await new SignJWT({scope:"research:read",client_id:clientId})
      .setProtectedHeader({alg:"RS256",kid:jwk.kid}).setIssuer(issuer)
      .setAudience(origin+"/mcp").setSubject(subject).setExpirationTime("5m").sign(privateKey);
    const nativeFetch=globalThis.fetch;
    const introspectionModes=[];
    globalThis.fetch=async (input,init)=>{
      // Construct an actual Worker Request before serving the fixture response.
      const request=new Request(input,init);
      const url=new URL(request.url);
      if(url.origin===issuer && url.pathname==="/oauth2/jwks")return Response.json({keys:[jwk]});
      if(url.origin!==issuer || url.pathname!=="/oauth2/introspection" || request.method!=="POST")
        throw new Error("Unexpected upstream request");
      const form=new URLSearchParams(await request.text());
      if(form.get("token")!==token || form.get("client_secret")!=="fixture-secret")
        throw new Error("Unexpected introspection request");
      introspectionModes.push(request.redirect);
      if(redirect)return Response.redirect("https://redirect-fixture.invalid/",307);
      return Response.json({active:true,token_type:"access_token",iss:issuer,sub:subject,client_id:clientId});
    };
    try{
      const verify=createDelegateVerifier({
        THESISTRACE_PUBLIC_ORIGIN:origin,WORKOS_CONNECT_ISSUER:issuer,
        WORKOS_CONNECT_CLIENT_ID:"client_gateway",WORKOS_CONNECT_CLIENT_SECRET:"fixture-secret",
      });
      const actor=await verify("Bearer "+token);
      return Response.json({subject:actor?.subject,scopes:[...actor.scopes],introspectionModes});
    }catch(error){
      return Response.json({error:error.body?.error?.code??error.name,introspectionModes},{status:error.status??500});
    }finally{
      globalThis.fetch=nativeFetch;
    }
  },
};
