import Markdown from "react-markdown";
import remarkCjkFriendly from "remark-cjk-friendly";
import remarkGfm from "remark-gfm";

export default function ConsoleMarkdown({text}:{text:string}) {
  return <div className="console-markdown"><Markdown remarkPlugins={[remarkGfm,remarkCjkFriendly]}>{text}</Markdown></div>;
}
