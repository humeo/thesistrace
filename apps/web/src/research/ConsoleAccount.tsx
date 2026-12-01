import { CaretRight, ChatCircle, CreditCard, Monitor, Moon, Smiley, SmileyAngry, SmileyMeh, SmileySad, Sun } from "@phosphor-icons/react";
import { ConsoleIcon } from "./ConsoleIcon";
import { useMutation } from "@tanstack/react-query";
import { useRef, useState } from "react";
import limits from "../../../auth/src/quota-policy.config.json";
import { Button } from "../components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "../components/ui/dialog";
import { Popover, PopoverContent, PopoverTrigger } from "../components/ui/popover";
import { RadioGroup, RadioGroupItem } from "../components/ui/radio-group";
import { Textarea } from "../components/ui/textarea";
import { request } from "./workspace-request";

export type ConsoleIdentity = { researcher_id: string; email: string; name: string; plan: keyof typeof limits.plans };
export type ConsoleTheme = "dark" | "light" | "system";
const themes = [
  { id: "dark", label: "深色", Icon: Moon },
  { id: "light", label: "浅色", Icon: Sun },
  { id: "system", label: "跟随系统", Icon: Monitor },
] as const;
const sentiments = [
  { id: "very_unhappy", label: "很不满意", Icon: SmileyAngry },
  { id: "unhappy", label: "不太满意", Icon: SmileySad },
  { id: "neutral", label: "还可以", Icon: SmileyMeh },
  { id: "happy", label: "很喜欢", Icon: Smiley },
] as const;
type Sentiment = (typeof sentiments)[number]["id"];

function Feedback({ close }: { close: () => void }) {
  const [draft, setDraft] = useState("");
  const [sentiment, setSentiment] = useState<Sentiment | null>(null);
  const [invalid, setInvalid] = useState(false);
  const submitted = useRef<{ value: string; id: string } | null>(null);
  const field = useRef<HTMLTextAreaElement>(null);
  const send = useMutation({
    mutationFn: (body: { request_id: string; text: string; sentiment: Sentiment | null }) =>
      request("/api/workspace/feedback", undefined, "POST", body),
    onSuccess: close,
  });
  return <form onSubmit={event => {
    event.preventDefault();
    const text = draft.trim();
    if (!text && !sentiment) {
      setInvalid(true);
      field.current?.focus();
      return;
    }
    if (send.isPending) return;
    const value = JSON.stringify([text, sentiment]);
    if (submitted.current?.value !== value) submitted.current = { value, id: crypto.randomUUID() };
    send.mutate({ request_id: submitted.current.id, text, sentiment });
  }}>
    <div className="grid gap-1.5 p-2">
      <Textarea ref={field} autoFocus aria-label="写下你的反馈" placeholder="写下你的反馈…" maxLength={4000}
        className="min-h-25 resize-none bg-background" value={draft}
        onChange={event => { setDraft(event.target.value); setInvalid(false); send.reset(); }} />
      {invalid && <p role="alert" className="mx-1 text-xs text-muted-foreground">写下反馈，或选一个表情。</p>}
      {send.isError && <p role="alert" className="mx-1 text-xs text-destructive">发送失败，请重试。</p>}
    </div>
    <div className="flex h-13.5 items-center justify-between border-t border-border px-3">
      <RadioGroup aria-label="使用感受" value={sentiment ?? ""} onValueChange={value => {
        setSentiment(value as Sentiment); setInvalid(false); send.reset();
      }} className="flex items-center gap-0.5">
        {sentiments.map(({ id, label, Icon }) => (
          <RadioGroupItem key={id} value={id} aria-label={label} title={label}
            className="console-sentiment">
            <Icon size={18} aria-hidden="true" />
          </RadioGroupItem>
        ))}
      </RadioGroup>
      <Button type="submit" size="sm" disabled={send.isPending}>{send.isPending ? "发送中…" : "发送"}</Button>
    </div>
  </form>;
}

export function ConsoleAccount({ account, theme, onTheme, collapsed }: {
  account: ConsoleIdentity; theme: ConsoleTheme; onTheme: (value: ConsoleTheme) => void; collapsed: boolean;
}) {
  const [view, setView] = useState<"account" | "feedback" | "theme" | null>(null);
  const [panel,setPanel]=useState<"profile"|"plans"|null>(null);
  const trigger=useRef<HTMLButtonElement>(null);
  function show(which:"profile"|"plans"){setView(null);setPanel(which);}
  const displayName = account.name || account.email;
  const avatar = displayName.slice(0, 1).toUpperCase();
  const close = () => setView(null);
  return <><Popover open={view !== null} onOpenChange={open => setView(open ? "account" : null)}>
    <PopoverTrigger render={<Button ref={trigger} variant="ghost" className="h-10 w-full justify-start gap-2.5" aria-label="个人账户" />}>
      <span className="grid size-7 shrink-0 place-items-center rounded-full bg-muted text-xs text-foreground">{avatar}</span>
      {!collapsed && <><span className="min-w-0 flex-1 truncate text-left">{displayName}</span><ConsoleIcon name="chevrons" /></>}
    </PopoverTrigger>
    <PopoverContent side="top" align="start" sideOffset={12} aria-label={view === "feedback" ? "意见反馈" : "个人账户"}
      className={view === "feedback" ? "w-86 p-0" : "w-62 gap-1 p-1.5"}>
      {view === "feedback" && <Feedback close={close} />}
      {view === "account" && <>
        <Button variant="ghost" className="h-auto justify-start" aria-label="账户资料" onClick={()=>show("profile")}>
          <span className="grid size-8 place-items-center rounded-full bg-muted">{avatar}</span>
          <span className="grid min-w-0 flex-1 text-left"><strong className="truncate">{displayName}</strong><small className="truncate text-muted-foreground">{account.email}</small></span>
          <CaretRight/></Button>
        <Button variant="ghost" className="justify-start" onClick={() => setView("theme")}><Monitor/>外观主题<span className="ml-auto text-xs text-muted-foreground">{themes.find(item => item.id === theme)?.label}</span><CaretRight/></Button>
        <Button variant="ghost" className="justify-start" onClick={() => setView("feedback")}><ChatCircle/>意见反馈<CaretRight className="ml-auto"/></Button>
        <Button variant="ghost" className="justify-start" onClick={() => show("plans")}><CreditCard/>订阅与价格<CaretRight className="ml-auto"/></Button>
      </>}
      {view === "theme" && <>
        <Button variant="ghost" className="justify-start" onClick={() => setView("account")}>‹ 个人账户</Button>
        {themes.map(({ id, label, Icon }) => <Button key={id} variant="ghost" className="justify-start" aria-pressed={theme === id}
          onClick={() => { onTheme(id); setView("account"); }}><Icon />{label}{theme === id && <span className="ml-auto">✓</span>}</Button>)}
      </>}
    </PopoverContent>
  </Popover>
  {panel && <Dialog open onOpenChange={open=>{if(!open)setPanel(null);}}><DialogContent className={panel==="plans"?"console-pricing-modal":"console-profile-modal"} finalFocus={trigger} closeLabel="关闭">
    <DialogTitle>{panel==="plans"?"订阅与价格":"账户资料"}</DialogTitle>
    {panel==="profile"?<>
      <div className="flex items-center gap-3"><span className="grid size-9 place-items-center rounded-full bg-muted">{avatar}</span>{displayName}</div>
      <dl className="flex gap-8 border-t border-border py-3"><dt className="text-muted-foreground">账号邮箱</dt><dd>{account.email}</dd></dl>
    </>:<>
      <p className="text-muted-foreground">当前方案　<span className="capitalize">{account.plan}</span></p>
      <div className="grid grid-cols-3 gap-3">{Object.entries(limits.plans).map(([id,plan])=><section key={id} className="grid gap-3 rounded-lg border border-border p-4">
        <h3 className="capitalize">{id}</h3><strong className="text-xl">US${plan.monthly_price_usd} / 月</strong>
        <span>每天 {plan.daily_run_limit} 次研究</span><span>同时追踪 {plan.active_daily_track_limit} 个策略</span>
      </section>)}</div>
    </>}
    <footer className="mt-6 flex items-end justify-between">
      {panel==="profile" && <form action="/auth/logout" method="post"><Button variant="ghost" type="submit">退出登录</Button></form>}
      <Button variant="outline" className="ml-auto" onClick={()=>setPanel(null)}>完成</Button>
    </footer>
  </DialogContent></Dialog>}</>;
}
