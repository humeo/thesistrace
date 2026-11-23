export const projectsEn = {
  experiment:"Experiment", queuedState:"Queued", running:"Running", cancelling:"Cancelling", cancelled:"Cancelled", succeeded:"Succeeded", failedState:"Failed",
  queued:"Queued for the next reply", paused:"Queued · send a message to resume", failed:"The assistant could not complete this reply.",
  space:"Research workspace", projects:"Projects", title:"Project name", create:"Create project",
  createChat:"New conversation", chat:"Conversation", chats:"Conversations", reports:"Referenced reports",
  records:"Research records", openReport:"Open report", reference:"Add report to this conversation",
  chooseReport:"Choose a published report", start:"Start a conversation in this project.",
  select:"Choose a project or create one to begin.", error:"The workspace request failed.", retry:"Retry",
  message:"Ask a research question", send:"Send", older:"Earlier messages", you:"You", assistant:"Research Agent",
  working:"Preparing a reply…", loading:"Loading…", referenceAction:"Discuss in workspace",
} as const;
export const projectsZh = {
  experiment:"实验", queuedState:"已受理", running:"运行中", cancelling:"取消中", cancelled:"已取消", succeeded:"已成功", failedState:"已失败",
  queued:"已排队，等待回复", paused:"已排队，发送消息可继续", failed:"助手未能完成这次回复。",
  space:"研究工作区", projects:"项目", title:"项目名称", create:"创建项目",
  createChat:"新建对话", chat:"对话", chats:"对话", reports:"引用的报告",
  records:"研究记录", openReport:"打开报告", reference:"引用到当前对话",
  chooseReport:"选择已发布的报告", start:"在这个项目中开始一段对话。",
  select:"选择或创建一个项目，开始研究。", error:"工作区请求失败。", retry:"重试",
  message:"输入研究问题", send:"发送", older:"较早的消息", you:"你", assistant:"研究助手",
  working:"正在生成回复…", loading:"正在读取…", referenceAction:"在工作区讨论",
} satisfies Record<keyof typeof projectsEn,string>;
