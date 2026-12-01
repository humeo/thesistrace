import type { CSSProperties } from "react";

export type ConsoleIconName = "sidebar-search" | "panel-left" | "square-pen" | "history" | "books"
  | "calendar" | "database" | "plus" | "folder" | "document" | "clock" | "steer" | "trash" | "more"
  | "stop" | "running" | "check" | "question" | "chevrons" | "chevron-right" | "chevron-left" | "down"
  | "send" | "copy" | "edit" | "link" | "image" | "file" | "close" | "alert" | "upload";

export function ConsoleIcon({name}: {name: ConsoleIconName}) {
  return <span aria-hidden="true" data-name={name} className="console-icon" style={{"--glyph": `url(/console-icons/${name}.svg)`} as CSSProperties} />;
}
