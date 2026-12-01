import { ConsoleIcon } from "./ConsoleIcon";
import { createContext, isValidElement, lazy, Suspense, useContext, type ComponentProps, type ReactNode } from "react";
import Markdown, { type Components, type ExtraProps } from "react-markdown";
import remarkCjkFriendly from "remark-cjk-friendly";
import remarkGfm from "remark-gfm";
import { Table, TableHead } from "../components/ui/table";
import { CopyButton } from "../mcp/CopyButton";

const Highlight = lazy(() => import("./ConsoleCodeHighlight"));

type MarkdownElement = NonNullable<ExtraProps["node"]>;
const TableCopy = createContext<{ cell: MarkdownElement; text: string } | null>(null);

function elements(children: MarkdownElement["children"] = []) {
  return children.filter(child => child.type === "element");
}

function cellText(node: MarkdownElement["children"][number]): string {
  if (node.type === "text") return node.value;
  return node.type === "element" ? node.children.map(cellText).join("") : "";
}

function MarkdownTable({ node, children }: ComponentProps<"table"> & ExtraProps) {
  const sections = elements(node?.children);
  const [header] = elements(sections.find(section => section.tagName === "thead")?.children);
  const cell = elements(header?.children).at(-1);
  const text = sections.flatMap(section => elements(section.children)
    .map(row => elements(row.children).map(cellText).join("\t"))).join("\n");

  return <div className="console-markdown-table">
    <TableCopy.Provider value={cell ? { cell, text } : null}>
      <Table scrollLabel="表格内容">{children}</Table>
    </TableCopy.Provider>
  </div>;
}

function MarkdownTableHead({ node, children, ...props }: ComponentProps<"th"> & ExtraProps) {
  const copy = useContext(TableCopy);
  if (!copy || node !== copy.cell) return <TableHead {...props}>{children}</TableHead>;

  return <TableHead {...props} aria-label={cellText(copy.cell)}>
    <div className="console-table-heading">
      <span>{children}</span>
      <CopyButton icon={<ConsoleIcon name="copy" />} text={copy.text} label="复制表格" iconOnly />
    </div>
  </TableHead>;
}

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
  table: MarkdownTable,
  th: MarkdownTableHead,
  img: ({ alt }) => alt || null,
};

export default function ConsoleMarkdown({ text }: { text: string }) {
  return <div className="console-markdown">
    <Markdown skipHtml components={components} remarkPlugins={[remarkGfm, remarkCjkFriendly]}>{text}</Markdown>
  </div>;
}
