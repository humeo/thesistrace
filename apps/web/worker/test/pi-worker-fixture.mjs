import { createModels } from "@earendil-works/pi-ai/models";
import { fauxAssistantMessage, fauxProvider } from "@earendil-works/pi-ai/providers/faux";
import { PersonalWorkspace } from "../personal-workspace.mjs";

export class TestWorkspace extends PersonalWorkspace {
  instance = crypto.randomUUID();
  async fetch(request) {
    const path = new URL(request.url).pathname;
    if (path === "/fixture/instance") return Response.json(this.instance);
    if (path === "/fixture/restart") {
      await this.state.storage.sync();
      this.state.abort("Acceptance restart");
    }
    return super.fetch(request);
  }
  agent() {
    const model = fauxProvider();
    model.setResponses(Array.from({length:12},() => fauxAssistantMessage("回复已保存。")));
    const models = createModels();
    models.setProvider(model.provider);
    return {models,model:{provider:"faux",modelId:"faux-1"}};
  }
}
export default {fetch(request,env) {
  const name = request.headers.get("x-fixture-object");
  return env.WORKSPACES.get(env.WORKSPACES.idFromName(name)).fetch(request);
}};
