// Throwaway design controls. Only imported by development-only prototypes.
import { useEffect } from "react";
import { ArrowLeft, ArrowRight } from "@phosphor-icons/react";
import { Button } from "../ui/button";

export const prototypeVariants = [
  { key: "A", name: "策略总览", explanation: "收益为主线，持仓与调仓同屏" },
  { key: "B", name: "每日复盘", explanation: "沿时间线解释每一天发生了什么" },
  { key: "C", name: "多策略看板", explanation: "先比较策略，再展开详情" },
] as const;
export type PrototypeVariant = typeof prototypeVariants[number]["key"];

export function PrototypeSwitcher({ variant, onChange, demo, onDemoChange }: {
  variant: PrototypeVariant; onChange: (value: PrototypeVariant) => void;
  demo: boolean; onDemoChange: (value: boolean) => void;
}) {
  const index = prototypeVariants.findIndex(item => item.key === variant);
  const cycle = (delta: number) => onChange(prototypeVariants[(index + delta + 3) % 3].key);
  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      const target = event.target;
      if (target instanceof HTMLElement && target.closest("input, textarea, select, [contenteditable], [role=dialog]")) return;
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      event.preventDefault();
      cycle(event.key === "ArrowRight" ? 1 : -1);
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });
  if (!import.meta.env.DEV) return null;
  return <aside aria-label="原型方案切换" className="fixed bottom-5 left-[calc(50%+120px)] z-40 flex w-max -translate-x-1/2 items-center gap-2 whitespace-nowrap rounded-xl border border-[#626b87] bg-[#222633] p-2 text-white shadow-xl">
    <span className="shrink-0 px-2 text-xs text-[#c4c9d8]">设计原型</span>
    <Button variant="ghost" size="icon-sm" aria-label="上一个方案" onClick={() => cycle(-1)}><ArrowLeft /></Button>
    {prototypeVariants.map(item => <Button key={item.key} size="sm" variant={variant === item.key ? "default" : "ghost"} aria-pressed={variant === item.key} onClick={() => onChange(item.key)}>{item.key} {item.name}</Button>)}
    <Button variant="ghost" size="icon-sm" aria-label="下一个方案" onClick={() => cycle(1)}><ArrowRight /></Button>
    <span className="mx-1 h-5 border-l border-white/20" />
    <Button variant={demo ? "secondary" : "ghost"} size="sm" aria-pressed={demo} onClick={() => onDemoChange(!demo)}>{demo ? "演示数据" : "当前快照"}</Button>
  </aside>;
}
