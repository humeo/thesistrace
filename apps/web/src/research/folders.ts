import { i18n } from "../i18n";

export function folderDisplayName(folder: { id: string; name: string }): string {
  const t = i18n.getFixedT("zh-CN", "research");
  if (folder.id === "folder_default") return t("defaultFolder");
  if (folder.id === "folder_batch_research") return t("batchFolder");
  return folder.name;
}
