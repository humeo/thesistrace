import { ConsoleIcon } from "./ConsoleIcon";
import { Link } from "react-router";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "../components/ui/table";
import { ConversationActions } from "./ConversationActions";
import { ConversationStatus } from "./ConversationStatus";
import { chatLink, type ChatLink } from "./console-navigation";

const relativeTime = new Intl.RelativeTimeFormat("zh-CN",{numeric:"auto"});
function lastActive(timestamp:number) {
  if(!timestamp)return "—";
  const minutes=Math.max(0,Math.floor((Date.now()-timestamp)/60000));
  if(minutes<1)return "刚刚";
  if(minutes<60)return relativeTime.format(-minutes,"minute");
  const hours=Math.floor(minutes/60);
  if(hours<24)return relativeTime.format(-hours,"hour");
  if(hours<168)return relativeTime.format(-Math.floor(hours/24),"day");
  return new Intl.DateTimeFormat("zh-CN",{dateStyle:"short"}).format(timestamp);
}

export function ConversationList({items,label,attach}:{items:ChatLink[];label:string;attach?:string}) {
  return <Table aria-label={label} className="console-conversation-list"><TableHeader><TableRow>
    <TableHead>会话</TableHead><TableHead>状态</TableHead><TableHead>最近活动</TableHead><TableHead><span className="sr-only">操作</span></TableHead>
  </TableRow></TableHeader><TableBody>{items.map(chat=><TableRow key={chat.id}>
    <TableCell><Link to={chatLink(chat.project,chat.id,attach)}><ConsoleIcon name="document"/>{chat.title||"新建会话"}</Link></TableCell>
    <TableCell><ConversationStatus status={chat.status}/></TableCell>
    <TableCell>{chat.updated_at ? <time dateTime={new Date(chat.updated_at).toISOString()} title={new Date(chat.updated_at).toLocaleString("zh-CN")}>{lastActive(chat.updated_at)}</time> : "—"}</TableCell>
    <TableCell><ConversationActions chat={chat}/></TableCell>
  </TableRow>)}</TableBody></Table>;
}
