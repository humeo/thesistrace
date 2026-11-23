export function messageSessionTitle(message) {
  if (message === null) return null;
  const normalized = message.replace(/\s+/gu, " ").replace(/[\p{Default_Ignorable_Code_Point}\p{Cc}]/gu, "").trim();
  return [...normalized].slice(0,32).join("").trim() || null;
}
