/**
 * THROWAWAY PROTOTYPE: three structurally different Daily Track layouts on the
 * isolated browser fixture, selected with ?variant=A|B|C. No network requests.
 * All fabricated performance/history is explicitly labeled as demonstration data.
 * Question: overview, daily journal, or comparison-first workspace?
 */
import { useEffect, useState, type ReactNode } from "react";
import { ArrowUpRight, ArrowRight, CaretDown, CheckCircle, ClockCounterClockwise, Info, ListChecks, WarningCircle } from "@phosphor-icons/react";
import type { DailyTrackDetail } from "./DailyTracksPage";
import { Page, PageContent } from "../components/layout/Page";
import { Button } from "../components/ui/button";
import { Badge } from "../components/ui/badge";
import { Tabs, TabsList, TabsTrigger, TabsContent } from "../components/ui/tabs";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow, TableFooter } from "../components/ui/table";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "../components/ui/sheet";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "../components/ui/dropdown-menu";
import { PrototypeSwitcher, prototypeVariants, type PrototypeVariant } from "../components/product/PrototypeSwitcher";

const names: Record<string, string> = {
  run_f320ecd25cf8484da105: "20日动量策略",
  run_6233a0cd56154bfcac26: "5日反转策略",
  run_2c1da6c229c442a5b05b: "ROE质量策略",
};
const colors = ["#939df7", "#65c8b6", "#d8b574"];
const demoReturns = [0, .36, .71, .55, 1.12, 1.58, 1.24, 1.85, 2.27, 2.78, 3.31, 2.21, 1.93, 2.54, 2.89, 3.45, 3.23, 3.81, 4.12, 3.95, 4.24, 4.68];
const comparisonReturns = [demoReturns, [0,-.18,.04,.32,.12,-.27,.18,.63,.44,.82,1.06,.71,.35,.77,1.08,.87,1.35,1.64,1.42,1.75,1.63,1.92], [0,.16,.73,1.1,1.51,1.87,2.23,1.75,2.78,3.13,3.32,2.91,3.45,4.21,4.04,5.02,4.71,5.23,5.62,5.34,5.93,6.35]];
const demoDates = ["08-18", "08-19", "08-20", "08-21", "08-24", "08-25", "08-26", "08-27", "08-28", "08-31", "09-01", "09-02", "09-03", "09-04", "09-07", "09-08", "09-09", "09-10", "09-11", "09-14", "09-15", "09-16"];
const num = (value: number, digits = 2) => value.toLocaleString("zh-CN", { minimumFractionDigits: digits, maximumFractionDigits: digits });
const money = (value: number) => `¥${num(value)}`;
const percent = (value: number, sign = false) => `${sign && value > 0 ? "+" : ""}${num(value)}%`;
export type PrototypeTrack = Pick<DailyTrackDetail, "id" | "status" | "strategy_session" | "data_through_session" | "lag_sessions"> & {
  origin: Pick<DailyTrackDetail["origin"], "seed_run_id" | "strategy_session">;
  progress: Pick<DailyTrackDetail["progress"], "phase">;
  observation: Pick<DailyTrackDetail["observation"], "net_asset_value_cny" | "cash_cny" | "net_return" | "maximum_drawdown" | "transaction_cost_cny" | "session_count" | "selection_interval" | "returns"> & {
    holdings: Array<Pick<DailyTrackDetail["observation"]["holdings"][number], "instrument_id" | "shares" | "market_value_cny" | "weight">>;
  };
};
const trackStatusLabel = (track: PrototypeTrack) => track.status === "active"
  ? track.progress.phase === "up_to_date" ? "已更新至最新" : "等待更新"
  : ({ blocked: "更新受阻", stopping: "正在停止", stopped: "已停止" }[track.status]);
type Model = {
  raw: PrototypeTrack; id: string; name: string; color: string;
  nav: number; cash: number; ret: number; drawdown: number; fees: number;
  series: number[]; dates: string[]; origin: string; demo: boolean;
};
function model(track: PrototypeTrack, index: number, demo: boolean): Model {
  const observation = track.observation;
  const series = demo ? comparisonReturns[index % 3] : observation.returns.map(point => point.net_return * 100);
  let peak = 0;
  let drawdown = 0;
  for (const value of series) { peak = Math.max(peak, value); drawdown = Math.max(drawdown, (peak - value) / (100 + peak) * 100); }
  return {
    raw: track, id: track.id, name: names[track.origin.seed_run_id] ?? `策略 ${track.id.slice(6, 12)}`,
    color: colors[index % 3], nav: Number(observation.net_asset_value_cny), cash: Number(observation.cash_cny),
    ret: demo ? series[series.length - 1] : observation.net_return * 100,
    drawdown: demo ? drawdown : observation.maximum_drawdown * 100,
    fees: demo ? [42.18, 31.62, 156.73][index % 3] : Number(observation.transaction_cost_cny),
    series,
    dates: demo ? demoDates : observation.returns.map(point => point.session.slice(5)),
    origin: demo ? "2026-08-18" : track.origin.strategy_session, demo,
  };
}
type VariantProps = { selected: Model; models: Model[]; onSelect: (id: string) => void; onDetails: (kind: string) => void };

function MiniMetric({ label, value, note, accent = false }: { label: string; value: string; note?: string; accent?: boolean }) {
  return <div className="min-w-0"><div className="text-sm text-muted-foreground">{label}</div><div className={`mt-2 whitespace-nowrap text-2xl leading-8 font-semibold tabular-nums ${accent ? "text-[#a6afff]" : ""}`}>{value}</div>{note && <div className="mt-1 text-xs text-muted-foreground">{note}</div>}</div>;
}
function SectionHeading({ children, action }: { children: ReactNode; action?: ReactNode }) {
  return <div className="mb-4 flex items-center justify-between gap-4"><h2 className="m-0 text-base leading-6 font-semibold">{children}</h2>{action}</div>;
}
function StrategyPicker({ selected, models, onSelect }: Pick<VariantProps, "selected" | "models" | "onSelect">) {
  return <DropdownMenu><DropdownMenuTrigger render={<Button variant="ghost" className="-ml-3 h-11 gap-3 text-xl font-semibold" />}>
    {selected.name}<CaretDown className="size-4 text-muted-foreground" />
  </DropdownMenuTrigger><DropdownMenuContent align="start" className="min-w-56">{models.map(item => <DropdownMenuItem key={item.id} onClick={() => onSelect(item.id)}>{item.name}{item.id === selected.id ? <CheckCircle className="ml-auto" /> : null}</DropdownMenuItem>)}</DropdownMenuContent></DropdownMenu>;
}
function Identity({ selected, models, onSelect, onDetails }: VariantProps) {
  return <header className="flex items-center justify-between gap-6 border-b border-border pb-5">
    <div><div className="flex items-center gap-3"><StrategyPicker selected={selected} models={models} onSelect={onSelect} /><Badge variant={selected.raw.status === "blocked" ? "destructive" : "secondary"}>{trackStatusLabel(selected.raw)}</Badge></div>
      <p className="m-0 mt-1 text-sm text-muted-foreground">跟踪始于 {selected.origin}<span className="mx-4 text-border">/</span>数据截至 {selected.raw.data_through_session}</p></div>
    <Button variant="ghost" onClick={() => onDetails("策略来源")}>研究来源<ArrowUpRight /></Button>
  </header>;
}

function PerformancePlot({ tracks, height = 210 }: { tracks: Model[]; height?: number }) {
  const [hover, setHover] = useState<number | null>(null);
  const count = Math.max(...tracks.map(track => track.series.length));
  if (count < 2) return <div style={{ height }} className="flex flex-col items-center justify-center gap-3 rounded-lg border border-dashed border-border text-center"><ClockCounterClockwise className="size-6 text-muted-foreground" /><strong className="text-base font-medium">等待首次新增观察</strong><span className="text-sm text-muted-foreground">跟踪起点与数据日期相同，当前没有新增收益记录。</span></div>;
  const allValues = tracks.flatMap(track => track.series);
  const lower = Math.min(0, ...allValues) - .45;
  const upper = Math.max(...allValues) + .7;
  const x = (index: number) => 36 + index / Math.max(1, count - 1) * 740;
  const y = (value: number) => 14 + (upper - value) / (upper - lower) * 157;
  const index = hover ?? count - 1;
  return <div>
    <div className="mb-2 flex min-h-6 flex-wrap items-center gap-x-5 gap-y-1 text-xs tabular-nums"><span className="text-muted-foreground">{tracks[0].dates[index] ?? ""}</span>{tracks.map(track => <span key={track.id} className="flex items-center gap-2"><i className="h-0.5 w-4" style={{ background: track.color }} />{track.name}<strong className="font-medium" style={{ color: track.color }}>{percent(track.series[index] ?? track.ret, true)}</strong></span>)}</div>
    <svg role="img" aria-label="跟踪收益曲线" viewBox="0 0 810 210" preserveAspectRatio="none" className="block w-full overflow-visible" style={{ height }} onPointerLeave={() => setHover(null)} onPointerMove={event => {
      const rect = event.currentTarget.getBoundingClientRect();
      setHover(Math.max(0, Math.min(count - 1, Math.round(((event.clientX - rect.left) / rect.width * 810 - 36) / 740 * (count - 1)))));
    }}>
      {[0, 1, 2, 3].map(step => { const value = lower + (upper - lower) * step / 3; return <g key={step}><line x1="36" x2="776" y1={y(value)} y2={y(value)} stroke="#23252a" strokeDasharray="3 5" /><text x="2" y={y(value) + 4} fill="#8a8f98" fontSize="16" opacity={height < 180 ? 0 : 1}>{value.toFixed(1)}%</text></g>; })}
      <line x1="36" x2="776" y1={y(0)} y2={y(0)} stroke="#4a4c59" strokeDasharray="4 5" />
      {tracks.map(track => <polyline key={track.id} points={track.series.map((value, i) => `${x(i)},${y(value)}`).join(" ")} fill="none" stroke={track.color} strokeWidth="2.3" strokeLinejoin="round" strokeLinecap="round" />)}
      {[0, Math.round((count - 1) / 3), Math.round((count - 1) * 2 / 3), count - 1].map(i => <text key={i} x={x(i)} y="202" fill="#8a8f98" fontSize="16" opacity={height < 180 ? 0 : 1} textAnchor={i === 0 ? "start" : i === count - 1 ? "end" : "middle"}>{tracks[0].dates[i]}</text>)}
      {hover !== null && <g><line x1={x(hover)} x2={x(hover)} y1="10" y2="176" stroke="#9c9dab" strokeDasharray="3 3" />{tracks.map(track => <circle key={track.id} cx={x(hover)} cy={y(track.series[hover] ?? 0)} r="4" fill={track.color} stroke="#010102" strokeWidth="2" />)}</g>}
    </svg>
    {height < 180 && <div className="flex justify-between text-xs text-muted-foreground"><span>{tracks[0].dates[0]}</span><span>{tracks[0].dates[count - 1]}</span></div>}
  </div>;
}

function Allocation({ selected, compact = false }: { selected: Model; compact?: boolean }) {
  const stock = (1 - selected.cash / selected.nav) * 100;
  return <div>
    <SectionHeading>账户配置</SectionHeading>
    <div className={`flex items-center gap-5 ${compact ? "" : "mb-5"}`}>
      <svg viewBox="0 0 112 112" aria-label={`股票 ${num(stock)}%，现金 ${num(100 - stock)}%`} className={`${compact ? "size-20" : "size-24"} shrink-0 -rotate-90`}><circle cx="56" cy="56" r="45" fill="none" stroke="#282b36" strokeWidth="11" /><circle cx="56" cy="56" r="45" fill="none" stroke={selected.color} strokeWidth="11" strokeDasharray={`${stock * 2.8274} 282.74`} /><g transform="rotate(90 56 56)"><text x="56" y="54" fill="#f7f8f8" textAnchor="middle" fontSize="20" fontWeight="600">{num(stock, 1)}%</text><text x="56" y="72" fill="#8a8f98" textAnchor="middle" fontSize="11">股票仓位</text></g></svg>
      <dl className="m-0 grid min-w-0 flex-1 gap-3 text-sm"><div className="flex justify-between gap-3"><dt className="text-muted-foreground">股票</dt><dd className="m-0 tabular-nums">{money(selected.nav - selected.cash)}</dd></div><div className="flex justify-between gap-3"><dt className="text-muted-foreground">现金</dt><dd className="m-0 tabular-nums">{money(selected.cash)}</dd></div></dl>
    </div>
    {!compact && <div className="grid grid-cols-2 gap-4 border-t border-border pt-4 text-sm"><div><div className="text-muted-foreground">持仓证券</div><div className="mt-1">{selected.raw.observation.holdings.length} 只</div></div><div><div className="text-muted-foreground">跟踪费用</div><div className="mt-1 tabular-nums">{money(selected.fees)}</div></div></div>}
  </div>;
}
function Holdings({ selected, limit }: { selected: Model; limit?: number }) {
  const holdings = limit ? selected.raw.observation.holdings.slice(0, limit) : selected.raw.observation.holdings;
  return <Table scrollLabel="原型持仓表" className="border-collapse tabular-nums [&_tr]:border-border [&_th]:text-sm [&_th]:font-normal [&_th]:text-muted-foreground [&_td]:px-0 [&_th]:px-0 [&_tr]:h-11">
    <TableHeader><TableRow><TableHead>证券代码</TableHead><TableHead className="text-right">股数</TableHead><TableHead className="text-right">市值</TableHead><TableHead className="text-right">权重</TableHead></TableRow></TableHeader>
    <TableBody>{holdings.map(item => <TableRow key={item.instrument_id}><TableCell>{item.instrument_id.replace(/^equity:/, "")}</TableCell><TableCell className="text-right">{num(item.shares, 0)}</TableCell><TableCell className="text-right">{money(Number(item.market_value_cny))}</TableCell><TableCell className="text-right"><span className="inline-block min-w-14">{percent(item.weight * 100)}</span></TableCell></TableRow>)}</TableBody>
    {!limit && <TableFooter><TableRow><TableCell>现金</TableCell><TableCell className="text-right">—</TableCell><TableCell className="text-right">{money(selected.cash)}</TableCell><TableCell className="text-right">{percent(selected.cash / selected.nav * 100)}</TableCell></TableRow></TableFooter>}
  </Table>;
}
function Changes({ selected, onDetails }: Pick<VariantProps, "selected" | "onDetails">) {
  return <div><SectionHeading action={<Button variant="ghost" size="sm" onClick={() => onDetails("调仓记录")}>查看记录<ArrowRight /></Button>}>最近变化</SectionHeading>
    {selected.demo ? <div className="grid gap-4 text-sm">
      <div className="flex gap-3"><span className="mt-1.5 size-1.5 shrink-0 rounded-full bg-[#939df7]" /><div className="flex-1"><div className="flex justify-between gap-3"><span>完成本次调仓</span><time className="text-xs text-muted-foreground">09-16</time></div><p className="m-0 mt-1 text-muted-foreground">买入 2 只，卖出 1 只</p></div></div>
      <div className="flex gap-3"><span className="mt-1.5 size-1.5 shrink-0 rounded-full bg-[#555963]" /><div className="flex-1"><div className="flex justify-between gap-3"><span>更新持仓与净值</span><time className="text-xs text-muted-foreground">09-15</time></div><p className="m-0 mt-1 text-muted-foreground">当日未调仓</p></div></div>
      <div className="flex gap-3"><span className="mt-1.5 size-1.5 shrink-0 rounded-full bg-[#555963]" /><div className="flex-1"><div className="flex justify-between gap-3"><span>产生选股信号</span><time className="text-xs text-muted-foreground">09-11</time></div><p className="m-0 mt-1 text-muted-foreground">等待下一次开盘执行</p></div></div>
    </div> : <div className="py-3 text-sm"><div>开始跟踪</div><p className="m-0 mt-2 text-muted-foreground">{selected.origin} 建立账户起点。尚无新增观察。</p></div>}
  </div>;
}

export function VariantA(props: VariantProps) {
  const { selected, onDetails } = props;
  const [tab, setTab] = useState("overview");
  return <div className="grid gap-6"><Identity {...props} />
    <div className="grid grid-cols-4 gap-8 py-1"><MiniMetric label="跟踪收益" value={percent(selected.ret, true)} note={`自 ${selected.origin}`} accent /><MiniMetric label="账户净值" value={money(selected.nav)} note="模拟账户 · 人民币" /><MiniMetric label="最大回撤" value={percent(selected.drawdown)} note="跟踪期间" /><MiniMetric label="已观察" value={`${selected.demo ? 22 : selected.raw.observation.session_count} 个交易日`} note={`最近观察 ${selected.raw.strategy_session}`} /></div>
    <Tabs value={tab} onValueChange={value => setTab(String(value))} className="gap-6"><TabsList variant="line" aria-label="策略内容"><TabsTrigger value="overview">总览</TabsTrigger><TabsTrigger value="holdings">持仓 {selected.raw.observation.holdings.length}</TabsTrigger><TabsTrigger value="activity">调仓与记录</TabsTrigger></TabsList>
      <TabsContent value="overview"><div className="grid grid-cols-[minmax(0,1fr)_290px] gap-8">
        <div className="min-w-0"><SectionHeading action={<Button size="xs" variant="ghost" onClick={() => onDetails("策略来源")}>查看原始回测<ArrowUpRight /></Button>}>收益表现</SectionHeading>
          <PerformancePlot tracks={[selected]} />
        </div><aside className="border-l border-border pl-7"><Allocation selected={selected} /></aside>
      </div>
      <div className="mt-7 grid grid-cols-[minmax(0,1fr)_290px] gap-8 border-t border-border pt-6"><section className="min-w-0"><SectionHeading action={<Button size="sm" variant="ghost" onClick={() => setTab("holdings")}>全部 {selected.raw.observation.holdings.length} 只<ArrowRight /></Button>}>持仓概览</SectionHeading><Holdings selected={selected} limit={4} /></section><aside className="border-l border-border pl-7"><Changes selected={selected} onDetails={onDetails} /></aside></div></TabsContent>
      <TabsContent value="holdings"><div className="grid grid-cols-[minmax(0,1fr)_290px] gap-8"><section><SectionHeading action={<Badge variant="outline">模拟持仓</Badge>}>当前持仓</SectionHeading><Holdings selected={selected} /></section><aside className="border-l border-border pl-7"><Allocation selected={selected} /><Button className="mt-6" variant="outline" onClick={() => onDetails("选股与风险")}>选股与风险详情<ArrowUpRight /></Button></aside></div></TabsContent>
      <TabsContent value="activity"><div className="grid grid-cols-[minmax(0,1fr)_290px] gap-8"><Changes selected={selected} onDetails={onDetails} /><div className="border-l border-border pl-7"><SectionHeading>调仓节奏</SectionHeading><p className="text-sm text-muted-foreground">{selected.raw.observation.selection_interval === null ? "条件触发" : `每 ${selected.raw.observation.selection_interval} 个交易日产生一次信号`}</p><Button variant="outline" onClick={() => onDetails("执行详情")}>查看执行详情</Button></div></div></TabsContent>
    </Tabs>
    <div className="flex gap-3 border-t border-border pt-3"><Button size="sm" variant="ghost" onClick={() => onDetails("执行详情")}>执行详情</Button><Button size="sm" variant="ghost" onClick={() => onDetails("策略来源")}>策略来源</Button></div>
  </div>;
}

export function VariantB(props: VariantProps) {
  const { selected, onDetails } = props;
  const days = selected.demo ? ["09-16", "09-15", "09-14", "09-11", "09-10", "09-09"] : [selected.raw.strategy_session.slice(5)];
  const [dayIndex, setDayIndex] = useState(0);
  const activeDay = days[Math.min(dayIndex, days.length - 1)];
  const seriesIndex = Math.max(0, selected.series.length - 1 - dayIndex);
  const today = selected.series[seriesIndex] ?? selected.ret;
  const yesterday = selected.series[Math.max(0, seriesIndex - 1)] ?? today;
  const daily = ((1 + today / 100) / (1 + yesterday / 100) - 1) * 100;
  const dayReturn = (offset: number) => { const current = Math.max(0, selected.series.length - 1 - offset); return ((1 + (selected.series[current] ?? 0) / 100) / (1 + (selected.series[Math.max(0, current - 1)] ?? 0) / 100) - 1) * 100; };
  const dayNav = selected.nav * (1 + today / 100) / (1 + selected.ret / 100);
  return <div className="grid gap-6"><Identity {...props} />
    <div className="grid grid-cols-[184px_minmax(0,1fr)] gap-8">
      <aside className="border-r border-border pr-5"><div className="mb-5 flex items-center justify-between text-sm"><strong className="font-medium">每日观察</strong><span className="text-muted-foreground">2026 / 09</span></div>
        <nav className="grid gap-2" aria-label="观察日期">{days.map((day, index) => <Button key={day} variant={activeDay === day ? "secondary" : "ghost"} onClick={() => setDayIndex(index)} aria-pressed={activeDay === day} className={`h-auto min-h-20 justify-start rounded-lg border-l-2 p-3 text-left ${activeDay === day ? "border-l-primary" : "border-l-transparent"}`}><div className="w-full"><div className="flex justify-between gap-3 text-base font-medium"><span>{day.replace("-", " / ")}</span>{index === 0 && <span className="text-xs font-normal text-muted-foreground">最新</span>}</div><div className="mt-2 flex justify-between gap-3 text-xs text-muted-foreground"><span>{selected.demo ? index === 0 || index === 3 ? "有调仓" : "持仓观察" : "开始跟踪"}</span>{selected.demo && <span className="tabular-nums">{percent(dayReturn(index), true)}</span>}</div></div></Button>)}</nav>
      </aside>
      <div className="min-w-0"><header className="mb-6 flex items-start justify-between"><div className="flex items-center gap-4"><div className="flex size-16 flex-col items-center justify-center rounded-lg border border-border bg-card"><span className="text-xs text-muted-foreground">{activeDay.slice(0, 2)} 月</span><strong className="mt-1 text-2xl">{activeDay.slice(3)}</strong></div><div><h2 className="m-0 text-xl font-semibold">{selected.demo ? dayIndex === 0 ? "调仓完成，持仓已更新" : "当日观察记录" : "已建立跟踪起点"}</h2><p className="m-0 mt-2 text-sm text-muted-foreground">{selected.demo ? "从收益变化到执行结果，按发生顺序复盘。" : "当前数据与起点同日，等待新的交易日数据。"}</p></div></div><Badge variant="outline">{selected.demo ? "观察完成" : "起点快照"}</Badge></header>
        <div className="grid grid-cols-3 gap-8 border-y border-border py-5"><MiniMetric label="当日收益" value={selected.demo ? percent(daily, true) : "—"} note={selected.demo ? `净值变化 ${money(dayNav * daily / (100 + daily))}` : "尚无新增观察"} accent /><MiniMetric label="当日账户净值" value={money(dayNav)} /><MiniMetric label="累计跟踪收益" value={percent(today, true)} /></div>
        <div className="mt-7 grid grid-cols-[minmax(0,1fr)_260px] gap-8"><div className="min-w-0"><SectionHeading>这一天发生了什么</SectionHeading>
          <ol className="m-0 list-none space-y-6 border-l border-border pl-5">
            <li className="relative"><span className="absolute -left-[25px] top-1.5 size-2 rounded-full bg-[#939df7]" /><div className="flex items-center justify-between"><strong className="text-sm font-medium">{selected.demo ? "开盘 · 执行上次选股信号" : "继承回测终态"}</strong><Badge variant="secondary">{selected.demo ? "已完成" : "已建立"}</Badge></div><p className="mb-3 mt-2 text-sm text-muted-foreground">{selected.demo ? dayIndex === 0 ? "买入 2 只，卖出 1 只；费用已计入账户净值。" : "本日没有新增调仓，沿用上一观察日持仓。" : "沿用原策略的持仓、现金及规则，建立每日观察起点。"}</p>
              {selected.demo && dayIndex === 0 && <div className="grid grid-cols-[1fr_auto_auto] gap-x-6 gap-y-3 rounded-lg border border-border bg-card p-4 text-sm tabular-nums"><span>600869.SH</span><span className="text-[#9aacee]">买入</span><span>100 股</span><span>600227.SH</span><span className="text-[#9aacee]">买入</span><span>500 股</span><span>演示卖出标的</span><span className="text-muted-foreground">卖出</span><span>100 股</span></div>}
            </li>
            <li className="relative"><span className="absolute -left-[25px] top-1.5 size-2 rounded-full bg-[#555963]" /><strong className="text-sm font-medium">{selected.demo ? "持仓 · 更新账户估值" : "确认持仓与现金"}</strong><p className="mb-2 mt-2 text-sm text-muted-foreground">{selected.raw.observation.holdings.length} 只证券，股票仓位 {percent((1 - selected.cash / selected.nav) * 100)}。</p><Button size="sm" variant="link" className="p-0" onClick={() => onDetails("完整持仓")}>查看全部持仓<ArrowRight /></Button></li>
            <li className="relative"><span className="absolute -left-[25px] top-1.5 size-2 rounded-full bg-[#555963]" /><strong className="text-sm font-medium">{selected.demo ? "收盘 · 检查策略与风险" : "等待后续观察"}</strong><p className="mb-2 mt-2 text-sm text-muted-foreground">{selected.demo ? "检查调仓条件与风险规则，保存下一次观察所需的策略状态。" : "新数据到达后，可以从这里查看每一天的收益和策略决策。"}</p><Button size="sm" variant="ghost" onClick={() => onDetails("选股与风险")}>查看决策依据<ArrowUpRight /></Button></li>
          </ol>
        </div><aside className="border-l border-border pl-6"><SectionHeading>跟踪走势</SectionHeading><PerformancePlot tracks={[selected]} height={150} /><div className="mt-6 border-t border-border pt-5"><SectionHeading>观察上下文</SectionHeading><dl className="m-0 grid gap-4 text-sm"><div><dt className="text-muted-foreground">跟踪起点</dt><dd className="m-0 mt-1">{selected.origin}</dd></div><div><dt className="text-muted-foreground">最大回撤</dt><dd className="m-0 mt-1 tabular-nums">{percent(selected.drawdown)}</dd></div><div><dt className="text-muted-foreground">调仓节奏</dt><dd className="m-0 mt-1">{selected.raw.observation.selection_interval === null ? "条件触发" : `每 ${selected.raw.observation.selection_interval} 个交易日`}</dd></div></dl></div><Button variant="ghost" size="sm" className="mt-5" onClick={() => onDetails("执行详情")}>执行详情<ArrowUpRight /></Button></aside></div>
      </div>
    </div>
  </div>;
}

export function VariantC(props: VariantProps) {
  const { selected, models, onSelect, onDetails } = props;
  const [included, setIncluded] = useState<string[]>(models.map(item => item.id));
  const chartModels = models.filter(item => included.includes(item.id));
  return <div className="grid gap-6"><header className="flex items-center justify-between border-b border-border pb-5"><div><h2 className="m-0 text-xl font-semibold">一起观察 {models.length} 条策略</h2><p className="m-0 mt-2 text-sm text-muted-foreground">同一观察窗口内比较收益、回撤与资金配置。</p></div><div className="text-right text-sm"><span className="flex items-center gap-2"><CheckCircle className="text-muted-foreground" />{models.length} 条策略已载入</span><p className="m-0 mt-1 text-xs text-muted-foreground">数据截至 {selected.raw.data_through_session}</p></div></header>
    <section><div className="mb-3 flex items-center justify-between"><h3 className="m-0 text-base font-semibold">跟踪收益对比</h3><div className="flex gap-2">{models.map(item => <Button key={item.id} variant={included.includes(item.id) ? "secondary" : "ghost"} size="sm" aria-pressed={included.includes(item.id)} onClick={() => setIncluded(value => value.includes(item.id) ? value.length > 1 ? value.filter(id => id !== item.id) : value : [...value, item.id])}><i className="size-1.5 rounded-full" style={{ background: item.color }} />{item.name.replace("策略", "")}</Button>)}</div></div><PerformancePlot tracks={chartModels.length ? chartModels : [selected]} height={195} /></section>
    <section className="border-t border-border pt-5"><SectionHeading>策略一览</SectionHeading><Table scrollLabel="策略对比表" className="border-collapse tabular-nums [&_tr]:border-border [&_th]:text-sm [&_th]:text-muted-foreground [&_td]:py-4"><TableHeader><TableRow><TableHead>策略</TableHead><TableHead className="text-right">跟踪收益</TableHead><TableHead className="text-right">最大回撤</TableHead><TableHead className="text-right">账户净值</TableHead><TableHead className="text-right">股票仓位</TableHead><TableHead className="text-right">持仓</TableHead><TableHead>状态</TableHead></TableRow></TableHeader><TableBody>{models.map(item => <TableRow key={item.id} data-state={item.id === selected.id ? "selected" : undefined}><TableCell><Button variant="ghost" className="-ml-2 justify-start" onClick={() => onSelect(item.id)}><i className="size-1.5 rounded-full" style={{ background: item.color }} />{item.name}{item.id === selected.id && <CaretDown />}</Button></TableCell><TableCell className="text-right" style={{ color: item.color }}>{percent(item.ret, true)}</TableCell><TableCell className="text-right">{percent(item.drawdown)}</TableCell><TableCell className="text-right">{money(item.nav)}</TableCell><TableCell className="text-right">{percent((1 - item.cash / item.nav) * 100)}</TableCell><TableCell className="text-right">{item.raw.observation.holdings.length} 只</TableCell><TableCell><span className="text-xs text-muted-foreground">{trackStatusLabel(item.raw)}</span></TableCell></TableRow>)}</TableBody></Table></section>
    <section className="grid grid-cols-[minmax(0,1fr)_300px] gap-8 rounded-xl border border-border bg-card p-5"><div className="min-w-0"><SectionHeading action={<Button size="sm" variant="ghost" onClick={() => onDetails("完整持仓")}>完整持仓<ArrowUpRight /></Button>}>{selected.name}<span className="ml-3 text-xs font-normal text-muted-foreground">持仓摘要</span></SectionHeading><Holdings selected={selected} limit={3} /></div><aside className="border-l border-border pl-7"><Changes selected={selected} onDetails={onDetails} /></aside></section>
    <p className="m-0 text-xs text-muted-foreground">{selected.demo ? "演示中的三条策略使用相同起点；真实比较需标明各自起点与覆盖区间。" : `当前 ${models.length} 条策略均尚无新增观察。`}</p>
  </div>;
}

export default function DailyTrackPrototype({ snapshots }: { snapshots: { current: PrototypeTrack[]; demo: PrototypeTrack[] } }) {
  const initial = new URLSearchParams(window.location.search);
  const [variant, setVariant] = useState<PrototypeVariant>((["A", "B", "C"].includes(initial.get("variant") ?? "") ? initial.get("variant") : "A") as PrototypeVariant);
  const [demo, setDemo] = useState(initial.get("data") !== "current");
  const [selectedId, setSelectedId] = useState(snapshots.current[0].id);
  const [details, setDetails] = useState<string | null>(null);
  useEffect(() => {
    function sync() { const params = new URLSearchParams(window.location.search); const value = params.get("variant"); if (value === "A" || value === "B" || value === "C") setVariant(value); setDemo(params.get("data") !== "current"); }
    window.addEventListener("popstate", sync);
    return () => window.removeEventListener("popstate", sync);
  }, []);
  function update(variantValue: PrototypeVariant, demoValue: boolean) {
    const next = new URL(window.location.href);
    next.searchParams.set("variant", variantValue);
    next.searchParams.set("data", demoValue ? "demo" : "current");
    window.history.replaceState(null, "", `${next.pathname}${next.search}`);
    window.dispatchEvent(new PopStateEvent("popstate"));
    setVariant(variantValue); setDemo(demoValue);
  }
  const models = snapshots[demo ? "demo" : "current"].map((value, index) => model(value, index, demo));
  const selected = models.find(value => value.id === selectedId) ?? models[0];
  const props = { selected, models, onSelect: setSelectedId, onDetails: setDetails };
  return <Page className="console-workspace" aria-label="每日跟踪设计原型"><PageContent className="pb-28">
    <div className="mb-5 flex items-center justify-between"><div className="flex items-baseline gap-4"><h1 className="m-0 text-2xl leading-8 font-semibold">每日跟踪</h1><span className="text-sm text-muted-foreground">{prototypeVariants.find(item => item.key === variant)?.explanation}</span></div><Badge variant="outline">{demo ? "布局演示 · 非真实业绩" : "当前快照 · 仅20日动量"}</Badge></div>
    {selected.raw.status === "blocked" || selected.raw.lag_sessions > 0 ? <div role="status" className="mb-5 flex items-center gap-3 rounded-lg border border-[#665832] bg-[#211b10] p-3 text-sm text-[#e0b95e]"><WarningCircle />{selected.raw.status === "blocked" ? "策略更新受阻" : `尚有 ${selected.raw.lag_sessions} 个交易日待观察`}，最近观察 {selected.raw.strategy_session}。</div> : null}
    {variant === "A" ? <VariantA key={`${selected.id}:${demo}`} {...props} /> : variant === "B" ? <VariantB key={`${selected.id}:${demo}`} {...props} /> : <VariantC key={demo ? "demo" : "current"} {...props} />}
    <PrototypeSwitcher variant={variant} onChange={value => update(value, demo)} demo={demo} onDemoChange={value => update(variant, value)} />
    <Sheet open={details !== null} onOpenChange={open => { if (!open) setDetails(null); }}><SheetContent className="overflow-y-auto p-6 sm:max-w-[600px]"><SheetHeader className="p-0 pr-8"><SheetTitle className="text-xl leading-7">{details}</SheetTitle><SheetDescription className="mt-2 text-sm">{selected.name} · {demo ? "布局演示，历史变化为样例" : "页面持仓快照 · 非实时数据"}</SheetDescription></SheetHeader>
      <div className="mt-7 grid gap-6">
        {details === "完整持仓" ? <><Allocation selected={selected} compact /><Holdings selected={selected} /></> : details === "调仓记录" ? <><Changes selected={selected} onDetails={setDetails} /><div className="flex gap-3 rounded-lg border border-border p-4 text-sm text-muted-foreground"><Info className="size-5 shrink-0" />{demo ? "以上为布局演示的事件样例；接入真实页面时按交易事件呈现证券、数量、费用与原因。" : "尚无新增观察，因此没有新的调仓记录。"}</div></> : details === "策略来源" ? <><div className="text-sm"><div className="mb-2 text-muted-foreground">研究记录</div><Button variant="link" nativeButton={false} render={<a href={`http://127.0.0.1:5173/research-runs/${selected.raw.origin.seed_run_id}`} target="_blank" rel="noreferrer" />} className="px-0">查看原始回测<ArrowUpRight /></Button></div><dl className="m-0 grid gap-5 text-sm"><div><dt className="text-muted-foreground">真实跟踪起点</dt><dd className="m-0 mt-2">{selected.raw.origin.strategy_session}</dd></div><div><dt className="text-muted-foreground">来源记录</dt><dd className="m-0 mt-2 break-all font-mono text-xs">{selected.raw.origin.seed_run_id}</dd></div><div><dt className="text-muted-foreground">跟踪标识</dt><dd className="m-0 mt-2 break-all font-mono text-xs">{selected.id}</dd></div></dl></> : details === "选股与风险" ? <><SectionHeading>策略决策</SectionHeading><div className="flex gap-3 text-sm"><ListChecks className="size-5 shrink-0" /><span>选股依据、权重资格与风险检查集中在这一层。</span></div><dl className="m-0 grid gap-5 text-sm"><div><dt className="text-muted-foreground">调仓节奏</dt><dd className="m-0 mt-2">每 {selected.raw.observation.selection_interval} 个交易日</dd></div><div><dt className="text-muted-foreground">持仓数量</dt><dd className="m-0 mt-2">{selected.raw.observation.holdings.length} 只证券</dd></div><div><dt className="text-muted-foreground">更多决策依据</dt><dd className="m-0 mt-2">此原型仅展示入口；真实规则保留在研究来源中。</dd></div></dl></> : <><SectionHeading>更新状态</SectionHeading><dl className="m-0 grid gap-5 text-sm"><div><dt className="text-muted-foreground">状态</dt><dd className="m-0 mt-1">{trackStatusLabel(selected.raw)}</dd></div><div><dt className="text-muted-foreground">最近观察</dt><dd className="m-0 mt-1">{selected.raw.strategy_session}</dd></div><div><dt className="text-muted-foreground">可用数据截至</dt><dd className="m-0 mt-1">{selected.raw.data_through_session}</dd></div><div><dt className="text-muted-foreground">待观察交易日</dt><dd className="m-0 mt-1">{selected.raw.lag_sessions}</dd></div></dl></>}
      </div>
    </SheetContent></Sheet>
  </PageContent></Page>;
}
