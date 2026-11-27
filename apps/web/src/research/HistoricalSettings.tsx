import type { ReactNode } from "react";
import { Link } from "react-router";
import { formatTimestamp } from "../i18n/format";
import type { ExperimentDetail } from "./ExperimentSummary";
import type { Manifest } from "./PublishedResearchWorkspace";

type Field = [string, ReactNode];

export function ReportFields({title, fields}: {title:string; fields:Field[]}) {
  return <section className="console-report-panel"><h2>{title}</h2><dl className="console-report-fields">
    {fields.map(([label,value])=><div key={label}><dt>{label}</dt><dd>{value ?? "—"}</dd></div>)}
  </dl></section>;
}

function marketTime(value:string) {
  return formatTimestamp(value,{timeZone:"Asia/Shanghai",dateStyle:"short",timeStyle:"short"})+"（上海时间）";
}

export function HistoricalSettings({data,report}: {data:ExperimentDetail;report?:Manifest}) {
  const {plan,run,derived_from:source}=data;
  const {strategy,label,metrics}=plan.task;
  const policy=strategy?.policy;
  const signals=Object.entries(data.resolved_signals);
  const origin=source && ("result_ref" in source && source.result_ref ?
    <Link to={"/research?"+new URLSearchParams({report:source.result_ref})}>{source.kind==="experiment"?"来源实验报告":"来源追踪报告"}</Link> :
    source.kind==="experiment" && <Link to={"/research?"+new URLSearchParams({experiment:source.experiment_id})}>来源实验</Link>);
  const common:Field[]=[
    ["决策区间",run.period.decision_from+" 至 "+run.period.decision_to],["观察截止",marketTime(run.period.observe_through)],
    ["研究假设",data.hypothesis],["行情版本",report?.data_ref ?? run.data_ref ?? "开跑时选择最新可用行情"],["目录版本",plan.catalog_ref],["冻结方案",data.plan_ref],
    ["来源",origin || "独立实验"],["研究语言版本",plan.language_version],
  ];
  const portfolio:Field[]=[];
  if(strategy && policy){
    const {schedule}=strategy;
    const names={buy_notional:"定额买入",top_k_equal_weight:"前 K 名等权",direct_python:"Python 策略",framework:"组合框架策略"};
    portfolio.push(["策略类型",names[policy.kind]]);
    if(policy.kind==="top_k_equal_weight")portfolio.push(["持股数量",policy.k],["同分排序","证券代码升序"]);
    if(policy.kind==="buy_notional")portfolio.push(["证券",policy.asset],["单次买入金额",policy.amount+" "+policy.currency]);
    if("fee_budget" in policy)portfolio.push(["费用预算",policy.fee_budget==="within_target"?"计入目标金额":"另行支付"]);
    if("universe_ref" in policy)portfolio.push(["股票池",policy.universe_ref]);
    if(policy.kind==="framework")for(const [key,config] of Object.entries(policy.modules))portfolio.push([key,<pre>{JSON.stringify(config,null,2)}</pre>]);
    if(policy.kind==="direct_python")portfolio.push(["运行时",policy.program.runtime_ref],["策略源码",<pre>{policy.program.source}</pre>]);
    portfolio.push(["调仓频率","every_sessions" in schedule?"从首个决策日起，每 "+schedule.every_sessions+" 个交易日收盘决策":
      schedule.rule==="every_session"?"每个交易日收盘":"每月首个交易日收盘"]);
    const initial=run.initial_state;
    if(initial)portfolio.push(["初始账户",initial.kind==="cash"?initial.amount+" "+initial.currency:initial.account_ref]);
  }
  const execution:Field[]=strategy?[["成交时点",strategy.execution.at==="next_open"?"下一交易日开盘":"下一交易日收盘"],
    ["市场规则",strategy.execution.market_rules_ref],["费用模型",strategy.execution.cost_model_ref],["未成交余量","取消"]]:[];
  if(report?.last_valued_at)execution.push(["最近估值",marketTime(report.last_valued_at)]);
  if(report?.account_snapshot)execution.push(["结算时点",marketTime(report.account_snapshot.as_of)]);
  if(report?.benchmark_baseline)execution.push(["收益基准","沪深 300 价格指数"],["基期收盘",report.benchmark_baseline.as_of && marketTime(report.benchmark_baseline.as_of)]);
  const metricNames:Record<string,string>={mean_daily_rank_ic:"平均 Rank IC",quintile_returns:"五分组收益"};
  return <div className="console-report-stack">
    <ReportFields title="实验与数据" fields={common}/>
    {portfolio.length>0 && <ReportFields title="组合构建" fields={portfolio}/>}
    {signals.map(([name,{definition:s}])=><ReportFields key={name} title={signals.length===1?"因子信号":"因子信号 · "+name}
      fields={[["股票池",s.universe_ref],["信号表达式",<code>{s.expression}</code>],["决策时点","收盘后"],
        ["排序方向","分数越高越优先"],["中性化",s.neutralization==="industry"?"行业中性化":"无"],["缺失值","排除无效样本"]]}/>)}
    {label && <ReportFields title="标签与统计" fields={[["标签价格","复权开盘价"],["入场偏移","决策后第 "+label.entry_offset_sessions+" 个交易日"],
      ["持有周期",label.holding_sessions.join("、")+" 个交易日"],["所选指标",metrics?.map(m=>metricNames[m]??m).join("、")]]}/>}
    {execution.length>0 && <ReportFields title="执行与估值" fields={execution}/>}
  </div>;
}
