import { ConsoleIcon } from "./ConsoleIcon";
import { defineCatalog, type Spec } from "@json-render/core";
import { createRenderer } from "@json-render/react";
import { schema } from "@json-render/react/schema";
import { createContext, useContext } from "react";
import { CopyButton } from "../mcp/CopyButton";
import { Link } from "react-router";
import { z } from "zod";
import { useTranslation } from "../i18n";
import { ExperimentSummary, useExperiment } from "./ExperimentSummary";
import { ResearchBatchCard } from "./ResearchBatchCard";

import {comparisonProps,sourceProps,summaryProps} from "./presentation-schema";
import {Table,TableHeader,TableHead,TableRow,TableBody,TableCell} from "../components/ui/table";

const id = z.string().min(1).max(128);
const catalog = defineCatalog(schema, {
  components: {
    Findings:{description:"研究结论",props:z.object({}),slots:["default"]},
    ResultSummary:{description:"一项研究结论及依据",props:summaryProps},
    ComparisonTable:{description:"按相同维度对比研究结果",props:comparisonProps},
    SourceList:{description:"研究过程中读取的来源",props:sourceProps},
    Experiment: { description: "研究实验及其报告", props: z.object({experiment_id: id, state: z.enum(["queued","running","succeeded","failed","cancelling","cancelled"]), result_ref: id.nullable()}) },
    ResearchBatch: { description: "批量研究进度", props: z.object({batch_id: id}) },
  }, actions: {},
});

const Expanded = createContext(false);

function Details({ id }: { id: string }) {
  const query = useExperiment(id);
  return query.data ? <ExperimentSummary data={query.data} /> : <span role="status">{query.isError ? "读取研究详情失败" : "正在读取研究详情…"}</span>;
}

const Surface = createRenderer(catalog, {
  Findings:({children})=><div className="grid gap-4">{children}</div>,
  ResultSummary:({element:{props}})=><section className="console-finding-summary"><h3>{props.title}</h3><p>{props.description}</p></section>,
  ComparisonTable:({element:{props}})=><section className="console-result-card"><header className="console-finding-tools"><h3>{props.caption}</h3><CopyButton icon={<ConsoleIcon name="copy"/>} label="复制表格" iconOnly text={[props.columns,...props.rows].map(row=>row.join("\t")).join("\n")}/></header><Table aria-label={props.caption}>
    <TableHeader><TableRow>{props.columns.map((name,i)=><TableHead key={i}>{name}</TableHead>)}</TableRow></TableHeader>
    <TableBody>{props.rows.map((row,i)=><TableRow key={i}>{row.map((cell,j)=><TableCell key={j}>{cell}</TableCell>)}</TableRow>)}</TableBody>
  </Table></section>,
  SourceList:({element:{props}})=><section className="console-finding-sources"><h3>来源</h3><ul>{props.items.map(item=>{
    if(item.url.startsWith("/research?"))return <li key={item.url}><Link to={item.url}>{item.title}</Link></li>;
    const url=new URL(item.url);
    return <li key={item.url}><a href={url.href} target="_blank" rel="noreferrer">{item.title}</a></li>;
  })}</ul><CopyButton icon={<ConsoleIcon name="copy"/>} label="复制来源引用" text={props.items.map(item=>item.title+" "+new URL(item.url,location.origin).href).join("\n")} iconOnly/></section>,
  Experiment: ({ element: {props} }) => {
    const expanded = useContext(Expanded);
    const { t } = useTranslation("projects");
    return <section className="console-result-card"><Link to={"/research?" + new URLSearchParams({experiment: props.experiment_id})}>
      {t("experiment")} · {props.experiment_id}</Link>
      <small>{t(`experimentState.${props.state}`)}</small>
      {expanded && <Details id={props.experiment_id} />}
      {props.result_ref && <Link to={"/research?" + new URLSearchParams({report: props.result_ref})}>{t("openReport")}</Link>}
    </section>;
  },
  ResearchBatch: ({ element: {props} }) => useContext(Expanded) ? <ResearchBatchCard id={props.batch_id} /> :
    <Link to={"/research?" + new URLSearchParams({batch: props.batch_id})}>批量研究 · {props.batch_id}</Link>,
});

export default function ResearchSurface({ spec, expanded }: { spec: Spec; expanded: boolean }) {
  return <Expanded.Provider value={expanded}><Surface spec={spec} /></Expanded.Provider>;
}
