import { ConsoleIcon } from "./ConsoleIcon";
import { isValidElement, lazy, Suspense, type ReactNode } from "react";
import Markdown, { type Components } from "react-markdown";
import remarkCjkFriendly from "remark-cjk-friendly";
import remarkGfm from "remark-gfm";
import { Table } from "../components/ui/table";
import { CopyButton } from "../mcp/CopyButton";

const Highlight = lazy(() => import("./ConsoleCodeHighlight"));

function CodeBlock({ children }: { children?: ReactNode }) {
  if (!isValidElement<{ className?: string; children?: string }>(children) || typeof children.props.children !== "string") {
    return <pre>{children}</pre>;
  }
  const source = children.props.children;
  const language = children.props.className?.match(/\blanguage-([^\s]+)/)?.[1] ?? "text";
  const code = source.replace(/\n$/, "");
  const plain = <pre><code>{code}</code></pre>;

  return <div className="console-code-block">
    <header><span>{language}</span><CopyButton icon={<ConsoleIcon name="copy"/>} text={source} label="复制代码" iconOnly /></header>
    {language === "text" ? plain :
      <Suspense fallback={plain}><Highlight language={language} code={code} /></Suspense>}
  </div>;
}

const components: Components = {
  pre: CodeBlock,
  table: ({node,children})=>{
    const plain=(child:NonNullable<typeof node>["children"][number]):string=>"value" in child ? child.value : child.children.map(plain).join("");
    const text=node?.children.filter(row=>row.type==="element").flatMap(section=>section.type==="element" ?
      section.children.filter(row=>row.type==="element").map(row=>row.type==="element" ?
        row.children.filter(cell=>cell.type==="element").map(plain).join("\t") : "") : []).join("\n") ?? "";
    return <div className="console-markdown-table"><CopyButton icon={<ConsoleIcon name="copy"/>} text={text} label="复制表格" iconOnly/><Table>{children}</Table></div>;
  },
  img: ({ alt }) => alt || null,
};

export default function ConsoleMarkdown({ text }: { text: string }) {
  return <div className="console-markdown">
    <Markdown skipHtml components={components} remarkPlugins={[remarkGfm, remarkCjkFriendly]}>{text}</Markdown>
  </div>;
}
