import Prism from "react-syntax-highlighter/dist/esm/prism-light";
import bash from "react-syntax-highlighter/dist/esm/languages/prism/bash";
import javascript from "react-syntax-highlighter/dist/esm/languages/prism/javascript";
import json from "react-syntax-highlighter/dist/esm/languages/prism/json";
import python from "react-syntax-highlighter/dist/esm/languages/prism/python";
import sql from "react-syntax-highlighter/dist/esm/languages/prism/sql";
import typescript from "react-syntax-highlighter/dist/esm/languages/prism/typescript";

for (const [name, grammar] of Object.entries({ bash, javascript, json, python, sql, typescript })) {
  Prism.registerLanguage(name, grammar);
}

export default function ConsoleCodeHighlight({ language, code }: { language: string; code: string }) {
  return <Prism language={language} useInlineStyles={false}>{code}</Prism>;
}
