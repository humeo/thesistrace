import { memo } from "react";
import { CodeHighlighter } from "@ant-design/x";
import { Typography } from "antd";
import XMarkdown, { type ComponentProps } from "@ant-design/x-markdown";
import "@ant-design/x-markdown/themes/dark.css";
import markedCjkFriendly from "marked-cjk-friendly";
import vscDarkPlus from "react-syntax-highlighter/dist/esm/styles/prism/vsc-dark-plus";
import { followCoreLink } from "../shell/navigation";
import { parseResearchRunHref } from "./toolResult";
import "./chatTypography.css";

// X Markdown uses Marked 15: reuse the extension's CJK emphasis tokenizer.
// Its separate strikethrough tokenizer requires a newer Marked grammar.
const MARKDOWN_CONFIG = { tokenizer: { emStrong: markedCjkFriendly().tokenizer?.emStrong }, gfm: true, renderer: { html: () => "" } };
const CODE_HIGHLIGHT_PROPS = { style: vscDarkPlus, customStyle: { margin: 0, borderRadius: 0, fontSize: 16 },
  codeTagProps: { style: { background: "transparent", fontSize: "inherit", fontFamily: "inherit", lineHeight: "inherit" } } };
const MARKDOWN_COMPONENTS = { a: SafeMarkdownLink, img: HiddenMarkdownImage, code: MarkdownCode };
const STREAMING_COMPONENTS = { ...MARKDOWN_COMPONENTS, "chat-markdown-preview": IncompleteMarkdown };
const STREAMING_CONFIG = { ...MARKDOWN_CONFIG, renderer: { html: ({ text }: { text: string }) =>
  /^<chat-markdown-preview data-raw="[^"<>]*" \/>$/.test(text.trim()) ? text : "" } };
const INCOMPLETE_COMPONENTS = { emphasis: "chat-markdown-preview", list: "chat-markdown-preview",
  "inline-code": "chat-markdown-preview", table: "chat-markdown-preview" };

export const AssistantMarkdown = memo(function AssistantMarkdown({ content, streaming = false }: { content: string; streaming?: boolean }) {
  // Keep Markdown's default code rules from overriding the theme and highlighter.
  return <XMarkdown content={content} config={streaming ? STREAMING_CONFIG : MARKDOWN_CONFIG} components={STREAMING_COMPONENTS}
    className="x-markdown-dark chat-markdown-reading" disableDefaultStyles={["code"]} streaming={{ hasNextChunk: streaming,
      incompleteMarkdownComponentMap: INCOMPLETE_COMPONENTS, enableAnimation: false }} />;
});

function MarkdownCode({ block, className, children }: ComponentProps) {
  if (typeof children !== "string") return null;
  if (!block) return <code>{children}</code>;
  const lang = className?.match(/(?:^|\s)language-([^\s]+)/)?.[1] ?? "text";
  // The default variable language import cannot be bundled by Vite. Full Prism
  // uses the library's static lazy import, so highlighting also works after build.
  return <CodeHighlighter lang={lang} prismLightMode={false} highlightProps={CODE_HIGHLIGHT_PROPS}>{children}</CodeHighlighter>;
}

/** Keep received text readable while the official renderer waits for syntax to close. */
function IncompleteMarkdown({ "data-raw": encoded, domNode }: ComponentProps) {
  if (typeof encoded !== "string") return null;
  let content: string;
  try { content = decodeURIComponent(encoded); } catch { return null; }
  const emphasis = content.match(/^(?:[-+*]\s{1,3})?([*_]{1,3})/)?.[1];
  if (domNode.parent?.type !== "tag" || domNode.parent.name !== "p") {
    return <XMarkdown content={content + (emphasis ?? (content.startsWith("`") ? "`" : ""))} config={MARKDOWN_CONFIG} components={MARKDOWN_COMPONENTS}
      className="x-markdown-dark chat-markdown-reading" disableDefaultStyles={["code"]} />;
  }
  if (emphasis) return <Typography.Text strong={emphasis.length > 1} italic={emphasis.length !== 2}>{content.slice(emphasis.length)}</Typography.Text>;
  return content.startsWith("`") ? <Typography.Text code>{content.slice(1)}</Typography.Text> : <Typography.Text>{content}</Typography.Text>;
}

function SafeMarkdownLink({ children, href }: ComponentProps) {
  const safeHref = parseResearchRunHref(typeof href === "string" ? href : undefined);
  return safeHref === null ? <Typography.Text className="chat-markdown-link-disabled" type="secondary">{children}</Typography.Text>
    : <Typography.Link className="chat-markdown-run-link" href={safeHref} onClick={followCoreLink}>{children}</Typography.Link>;
}

function HiddenMarkdownImage() { return null; }
