import gateway from "./gateway.mjs";
import {recoveryTick} from "./storage-restore.mjs";
import {deliverDue} from "./completion-events.mjs";
import {purgeExpiredSamples} from "./reports.mjs";
import {finishStopping} from "./forward-compute.mjs";

export {RestoreCoordinator} from "./storage-restore.mjs";
export {PersonalWorkspace} from "./personal-workspace.mjs";

async function maintain(env) {
  if(await recoveryTick(env))return;
  await Promise.all([deliverDue(env),purgeExpiredSamples(env),finishStopping(env.DB)]);
}

export default {
  fetch: gateway.fetch,
  scheduled(_controller,env,context) { context.waitUntil(maintain(env)); },
};
