import { isValidElement, lazy, Suspense, type ReactNode } from "react";
import Markdown, { type Components } from "react-markdown";
import remarkCjkFriendly from "remark-cjk-friendly";
import remarkGfm from "remark-gfm";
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
    <header><span>{language}</span><CopyButton text={source} label="复制代码" iconOnly /></header>
    {language === "text" ? plain :
      <Suspense fallback={plain}><Highlight language={language} code={code} /></Suspense>}
  </div>;
}

const components: Components = {
  pre: CodeBlock,
  img: ({ alt }) => alt || null,
};

export default function ConsoleMarkdown({ text }: { text: string }) {
  return <div className="console-markdown">
    <Markdown skipHtml components={components} remarkPlugins={[remarkGfm, remarkCjkFriendly]}>{text}</Markdown>
  </div>;
}
