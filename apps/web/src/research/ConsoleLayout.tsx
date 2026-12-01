import { useEffect, useLayoutEffect, useState, type ReactNode, type CSSProperties } from "react";
import { ConsoleIcon, type ConsoleIconName } from "./ConsoleIcon";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, Outlet, useLocation, useNavigate, useSearchParams } from "react-router";
import { Button } from "../components/ui/button";
import { Dialog, DialogContent, DialogTitle } from "../components/ui/dialog";
import { Input } from "../components/ui/input";
import { Sidebar, SidebarContent, SidebarFooter, SidebarGroup, SidebarGroupAction, SidebarGroupLabel, SidebarHeader, SidebarMenuButton, SidebarProvider } from "../components/ui/sidebar";
import { ConsoleAccount, type ConsoleIdentity, type ConsoleTheme } from "./ConsoleAccount";
import { chatLink, projectApi, standalone, projectsUrl, useProjects, useConversations, type ProjectLink } from "./console-navigation";
import type { History } from "./useConversation";
import { ConversationList } from "./ConversationList";
import { InputGroup, InputGroupAddon, InputGroupInput } from "../components/ui/input-group";
import { ConversationStatus } from "./ConversationStatus";
import { request } from "./workspace-request";
import "./console.css";

const destinations = [
  { to: "/research", label: "研究记录", icon: "books" },
  { to: "/daily-tracks", label: "每日追踪", icon: "calendar" },
  { to: "/data", label: "数据", icon: "database" },
] as const;

function NavItem({ to, label, icon, active, close, status, showTitle }: {
  to: string; label: string; icon: ConsoleIconName; active?: boolean; close?: () => void; status?: ReactNode; showTitle?: boolean;
}) {
  return <SidebarMenuButton render={<Link to={to} />} title={showTitle ? label : undefined} aria-label={label}
    aria-current={active ? "page" : undefined} isActive={active} onClick={close}>
    <ConsoleIcon name={icon} /><span>{label}</span>{status}
  </SidebarMenuButton>;
}

function NewProject({ close }: { close: () => void }) {
  const [title, setTitle] = useState("");
  const cache = useQueryClient();
  const navigate = useNavigate();
  const create = useMutation({
    mutationFn: () => request<ProjectLink>(projectsUrl, undefined, "POST", { title: title.trim() }),
    onSuccess: async project => {
      await cache.invalidateQueries({queryKey: ["projects"]});
      navigate(chatLink(project.id));
      close();
    },
  });
  return <Dialog open onOpenChange={open => { if (!open) close(); }}>
    <DialogContent closeLabel="关闭"><DialogTitle>创建项目</DialogTitle>
      <form className="grid gap-4" onSubmit={event => { event.preventDefault(); if (title.trim()) create.mutate(); }}>
        <label className="grid gap-1.5">项目名称<Input autoFocus value={title} maxLength={160} onChange={event => setTitle(event.target.value)} /></label>
        {create.isError && <p role="alert">未能创建项目，请重试。</p>}
        <div className="flex justify-end gap-2"><Button size="sm" variant="ghost" onClick={close} disabled={create.isPending}>取消</Button>
          <Button size="sm" type="submit" disabled={!title.trim() || create.isPending}>创建</Button></div>
      </form>
    </DialogContent>
  </Dialog>;
}

export function ConsoleHistory({ isDialog = false, close }: { isDialog?: boolean; close?: () => void }) {
  const [text, setText] = useState("");
  const chats = useConversations();
  const projects = useProjects();
  const items = chats.data?.items.filter(chat => (chat.title ?? "新建会话").toLocaleLowerCase().includes(text.trim().toLocaleLowerCase()));
  return <section className={isDialog ? "console-search-results" : "console-page console-history"}>
    {isDialog ? <DialogTitle>搜索会话</DialogTitle> : <h1>会话历史</h1>}
    <InputGroup><InputGroupAddon><ConsoleIcon name="sidebar-search"/></InputGroupAddon><InputGroupInput type="search" aria-label="搜索会话" placeholder="搜索会话" value={text} onChange={event => setText(event.target.value)} /></InputGroup>
    {chats.isPending && <p role="status">正在读取会话…</p>}
    {chats.isError && <Button variant="outline" onClick={() => void chats.refetch()}>重新读取会话</Button>}
    {items?.length === 0 && <p className="text-muted-foreground">{text ? "没有匹配的会话" : "还没有会话"}</p>}
    {isDialog ? <ul>{items?.map(chat => <li className="flex items-center" key={chat.id}>
      <Link className="console-history-row flex-1" to={chatLink(chat.project, chat.id)} onClick={close}>
        <ConsoleIcon name="document"/><span>{chat.title || "新建会话"}</span>
        <ConversationStatus status={chat.status}/><small>{projects.data?.items.find(project => project.id === chat.project)?.title}</small>
      </Link>
    </li>)}</ul> : Boolean(items?.length) && <ConversationList items={items??[]} label="会话历史"/>}
  </section>;
}

export function ConsoleLayout({ account }: { account: ConsoleIdentity }) {
  const [headerTools,setHeaderTools]=useState<HTMLDivElement|null>(null);
  const { pathname } = useLocation();
  const [search] = useSearchParams();
  const project = search.get("project");
  const chat = search.get("chat");
  const history = search.get("view") === "history";
  const projects = useProjects();
  const chats = useConversations();
  const [open, setOpen] = useState(() => localStorage.getItem("console.sidebar") !== "collapsed");
  const [dialog, setDialog] = useState<"project" | "search" | null>(null);
  const [theme, setTheme] = useState<ConsoleTheme>(() => {
    const saved = localStorage.getItem("console.theme");
    return saved === "system" || saved === "light" ? saved : "dark";
  });
  useLayoutEffect(() => {
    const media = matchMedia("(prefers-color-scheme: dark)");
    const sync = () => { document.body.dataset.consoleTheme = theme === "system" ? (media.matches ? "dark" : "light") : theme; };
    sync();
    media.addEventListener("change", sync);
    return () => { delete document.body.dataset.consoleTheme; media.removeEventListener("change", sync); };
  }, [theme]);
  useEffect(() => {
    function onSearch(event: KeyboardEvent) {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") { event.preventDefault(); setDialog("search"); }
    }
    window.addEventListener("keydown", onSearch);
    return () => window.removeEventListener("keydown", onSearch);
  }, []);
  const inWorkspace = pathname === "/workspace";
  const current = useQuery<History>({queryKey:["conversation",chat ? projectApi(project || standalone)+"/conversations/"+encodeURIComponent(chat) : null],enabled:false});
  const family = current.data?.family;
  const title = inWorkspace ? (history ? "会话历史" : search.get("view")==="instructions" ? "项目指令" : chats.data?.items.find(c => c.id===chat || (family && c.family===family))?.title || current.data?.title ||
    (search.has("new") ? "新建会话" : projects.data?.items.find(p => p.id === project)?.title) || "新建会话") : destinations.find(d => d.to === pathname)?.label;
  const projectTitle = projects.data?.items.find(item => item.id === project)?.title;
  function toggle() {
    localStorage.setItem("console.sidebar", open ? "collapsed" : "expanded");
    setOpen(!open);
  }
  return <SidebarProvider open={open} onOpenChange={setOpen} className="console-shell" style={{"--sidebar-width": "268px", "--sidebar-width-icon": "56px"} as CSSProperties}>
    <Sidebar collapsible="icon" aria-label="个人工作区">
      <SidebarHeader className="console-sidebar-header">
        {open && <Link to="/workspace" className="console-wordmark" aria-label="QAgentIs 首页" />}
        {open && <Button variant="ghost" size="icon-sm" aria-label="搜索会话" onClick={() => setDialog("search")}><ConsoleIcon name="sidebar-search"/></Button>}
        <Button variant="ghost" size="icon-sm" aria-label={open ? "收起侧边栏" : "展开侧边栏"} onClick={toggle}><ConsoleIcon name="panel-left"/></Button>
      </SidebarHeader>
      <SidebarContent>
        <SidebarGroup>
          <NavItem to="/workspace" label="新建会话" icon="square-pen" active={inWorkspace && !project && !chat && !history} showTitle={!open} />
          <NavItem to="/workspace?view=history" label="会话历史" icon="history" active={inWorkspace && history} showTitle={!open} />
        </SidebarGroup>
        <SidebarGroup>{open && <SidebarGroupLabel>研究工作区</SidebarGroupLabel>}
          {destinations.map(d => <NavItem key={d.to} {...d} active={pathname === d.to} showTitle={!open} />)}
        </SidebarGroup>
        {open && <><SidebarGroup><SidebarGroupLabel>项目</SidebarGroupLabel>
          <SidebarGroupAction aria-label="新建项目" onClick={() => setDialog("project")}><ConsoleIcon name="plus"/></SidebarGroupAction>
          {projects.data?.items.map(p => <NavItem key={p.id} to={chatLink(p.id)} label={p.title} icon="folder" active={inWorkspace && project === p.id && !chat} showTitle />)}
          {projects.isError && <Button variant="ghost" onClick={() => void projects.refetch()}>重新读取项目</Button>}
        </SidebarGroup>
        <SidebarGroup><SidebarGroupLabel>最近会话</SidebarGroupLabel>
          <SidebarGroupAction render={<Link to="/workspace" />} aria-label="最近会话中新建会话" title="新建会话"><ConsoleIcon name="plus" /></SidebarGroupAction>
          {chats.data?.items.slice(0, 12).map(c => <NavItem key={c.id} to={chatLink(c.project, c.id)} label={c.title || "新建会话"} icon="document" status={<ConversationStatus status={c.status}/>} active={inWorkspace && (c.id === chat || (!!family && c.family===family))} showTitle />)}
          {chats.isError && <Button variant="ghost" onClick={() => void chats.refetch()}>重新读取会话</Button>}
        </SidebarGroup></>}
      </SidebarContent>
      <SidebarFooter><ConsoleAccount account={account} collapsed={!open} theme={theme}
        onTheme={value => { setTheme(value); localStorage.setItem("console.theme", value); }} /></SidebarFooter>
    </Sidebar>
    <main className="console-main">
      <header className="console-header">{history && <><span className="text-muted-foreground">个人工作区</span><ConsoleIcon name="chevron-right"/></>}{inWorkspace && projectTitle && <>{chat || search.has("new") || search.get("view")==="instructions" ? <Link to={chatLink(project!)}>{projectTitle}</Link> : <span className="text-muted-foreground">项目</span>}<ConsoleIcon name="chevron-right" /></>}{destinations.some(item => item.to === pathname) && <><span className="text-muted-foreground">研究工作区</span><ConsoleIcon name="chevron-right" /></>}{title}<div ref={setHeaderTools} className="console-header-tools"/></header>
      <div key={pathname} className="console-content"><Outlet context={{owner:account.researcher_id,headerTools,projectTitle}} /></div>
    </main>
    {dialog === "project" && <NewProject close={() => setDialog(null)} />}
    {dialog === "search" && <Dialog open onOpenChange={value => { if (!value) setDialog(null); }}>
      <DialogContent closeLabel="关闭"><ConsoleHistory isDialog close={() => setDialog(null)} /></DialogContent>
    </Dialog>}
  </SidebarProvider>;
}
