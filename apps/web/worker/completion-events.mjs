// A claimed event becomes available again if the Worker stops before it records Pi's acknowledgement.
export async function deliverCompletion(env,id) {
  const event = await env.DB.prepare(`UPDATE research_events SET next_delivery=unixepoch()+60
    WHERE event_id=? AND delivered_at IS NULL AND next_delivery<=unixepoch()
    AND NOT EXISTS(SELECT 1 FROM recovery_event_holds h WHERE h.event_id=research_events.event_id)
    RETURNING event_id,event_type,researcher_id,request_id,experiment_id,batch_id,state,result_ref`).bind(id).first();
  if (!event) return;
  const object = env.WORKSPACES.get(env.WORKSPACES.idFromName(event.researcher_id));
  try {
    const response = await object.fetch(new Request("https://workspace.internal/events",{method:"POST",
      headers:{"x-workspace-researcher":event.researcher_id},body:JSON.stringify(event)}));
    if (!response.ok || (await response.json()).event_id !== event.event_id) return;
  } catch {
    // A timeout may follow a successful durable admission. The event ID survives the retry.
    return;
  }
  await env.DB.prepare("UPDATE research_events SET delivered_at=unixepoch() WHERE event_id=? AND delivered_at IS NULL")
    .bind(event.event_id).run();
}

export async function deliverDue(env) {
  const due = await env.DB.prepare(`SELECT event_id FROM research_events WHERE delivered_at IS NULL
    AND next_delivery<=unixepoch() AND NOT EXISTS(SELECT 1 FROM recovery_event_holds h WHERE h.event_id=research_events.event_id) ORDER BY next_delivery,event_id LIMIT 32`).all();
  for (const event of due.results) await deliverCompletion(env,event.event_id);
}

export async function notifyExperiment(env,id) {
  const member=await env.DB.prepare("SELECT batch_id FROM batch_members WHERE experiment_id=?").bind(id).first("batch_id");
  return deliverCompletion(env,member?"batch.finished."+member:"experiment.finished."+id);
}
