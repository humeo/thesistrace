import { ConsoleIcon } from "./ConsoleIcon";
import { ShieldCheck } from "@phosphor-icons/react";
import type { ChatLink } from "./console-navigation";

export function ConversationStatus({status}:{status:ChatLink["status"]}) {
  if (status==="idle") return null;
  const label = {unread:"新回复",running:"执行中",question:"待回答",approval:"待确认",failed:"失败"}[status];
  return <span className={"console-chat-status status-"+status} role="img" aria-label={label} title={label}>
    {status==="unread" ? <span /> : status==="running" ? <ConsoleIcon name="running"/> : status==="question" ? <ConsoleIcon name="question"/> : status==="approval" ? <ShieldCheck/> : <ConsoleIcon name="alert"/>}
  </span>;
}
