import {LiveDoc} from "@earendil-works/pi-durable";
import {ResearchError} from "./errors.mjs";

export async function activeSessionActor(workspace, sessionId) {
  const denied=()=>new ResearchError("FORBIDDEN","The originating login session is no longer active");
  if(!sessionId)throw denied();
  const researcher=await workspace.state.storage.get("researcher");
  const subject=await workspace.env.DB.prepare("SELECT workos_subject FROM researchers WHERE id=?").bind(researcher).first("workos_subject");
  if(!subject)throw denied();
  let after;
  do{
    let page;
    try{page=await workspace.listSessions(subject,{limit:100,...(after && {after})});}
    catch{throw new ResearchError("TEMPORARILY_UNAVAILABLE","Could not check the current login session");}
    const session=page.data.find(s=>s.id===sessionId);
    if(session){
      if(session.userId!==subject || session.status!=="active" || session.endedAt || !(session.expiresAt.getTime()>Date.now()))throw denied();
      return {subject,owner:true,source:"chat"};
    }
    after=page.listMetadata.after;
  }while(after);
  throw denied();
}

// Read protected metadata from the input Pi is processing. Model text and tool arguments never supply authority.
export async function originatingInput(workspace,api,context){
  const live=await api.snapshot(LiveDoc,api.conversationId,context);
  const id=live?.run?.inputs.at(-1);
  if(!id)throw new ResearchError("FORBIDDEN","Missing originating login session");
  const submission=await workspace.harness.submission(id,context);
  const {entry}=await submission.status(context);
  const metadata=await api.commit(async tx=>{
    const input=await tx.entry(entry);
    return {message_id:input.id,input_id:input.data?.event_id??input.data?.request_id,session_id:input.data?.session_id,project_id:input.data?.project_id};
  },context);
  return {...metadata,live};
}
