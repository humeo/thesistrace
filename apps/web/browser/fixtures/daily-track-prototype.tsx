// Offline design fixture: local assets and in-memory snapshots only, no auth or API.
import { createRoot } from "react-dom/client";
import { NotePencil, Database, Flask, ChartLineUp, ClockCounterClockwise, Plugs, ShieldCheck, CaretDown, SidebarSimple } from "@phosphor-icons/react";
import "../../src/styles.css";
import { i18n } from "../../src/i18n";
import { Brand } from "../../src/brand/Brand";
import { Button } from "../../src/components/ui/button";
import DailyTrackPrototype from "../../src/daily-tracks/DailyTrackPrototype";
import { prototypeSnapshots } from "../../src/daily-tracks/DailyTrackPrototype.snapshot";

void i18n.changeLanguage("zh-CN");
const routes = [
  { name: "新建对话", icon: NotePencil, path: "/chat" },
  { name: "数据", icon: Database, path: "/data" },
  { name: "研究", icon: Flask, path: "/research" },
  { name: "研究记录", icon: ChartLineUp, path: "/research-runs" },
  { name: "每日跟踪", icon: ClockCounterClockwise, path: "/daily-tracks" },
  { name: "MCP", icon: Plugs, path: "/connections/mcp" },
];

createRoot(document.getElementById("root")!).render(<div className="grid min-h-screen grid-cols-[240px_minmax(0,1fr)] bg-background text-foreground">
  <aside aria-label="产品导航参考" className="sticky top-0 flex h-screen flex-col border-r border-border bg-[#111216]">
    <div className="flex h-16 items-center gap-2 px-4"><Brand inverse size={24} wordmarkClassName="text-xl font-semibold" /><SidebarSimple className="ml-auto size-4 text-muted-foreground" /></div>
    <nav className="mt-3 grid gap-1 px-1">{routes.map(({ name, icon: Icon, path }) => <Button key={path} variant="ghost" nativeButton={false} render={<a href={`http://127.0.0.1:5173${path}`} target="_blank" rel="noreferrer" />} className={`h-10 justify-start gap-2 border-l-[3px] px-3 font-semibold ${name === "每日跟踪" ? "border-l-primary bg-[#22242c]" : "border-l-transparent text-secondary-foreground"}`}><Icon />{name}</Button>)}</nav>
    <div className="mt-6 border-t border-border px-4 pt-5"><div className="text-xs font-semibold text-muted-foreground">最近</div><div className="mt-6 text-sm text-muted-foreground">20日动量研究</div><div className="mt-6 text-sm text-muted-foreground">ROE质量研究</div></div>
    <div className="mt-auto flex h-12 items-center gap-2 px-5 text-sm text-muted-foreground"><ShieldCheck />管理</div>
    <div className="flex h-16 items-center gap-2 border-t border-border px-4 text-sm"><span className="flex size-7 items-center justify-center rounded-full bg-primary text-xs">P</span><span>原型预览</span><CaretDown className="ml-auto text-muted-foreground" /></div>
  </aside>
  <main className="min-w-0 px-8 py-8"><DailyTrackPrototype snapshots={prototypeSnapshots} /></main>
</div>);
