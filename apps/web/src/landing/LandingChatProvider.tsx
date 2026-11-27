import { XProvider } from "@ant-design/x";
import { App, theme } from "antd";
import enUS from "antd/locale/en_US";
import zhCN from "antd/locale/zh_CN";
import xEnUS from "@ant-design/x/locale/en_US";
import xZhCN from "@ant-design/x/locale/zh_CN";
import { useTranslation } from "react-i18next";
import type { ReactNode } from "react";

const CHINESE_LOCALE = { ...zhCN, ...xZhCN };
const ENGLISH_LOCALE = { ...enUS, ...xEnUS };
const CHAT_THEME = {
  inherit: false,
  algorithm: theme.defaultAlgorithm,
  token: {
    colorText: "#202124",
    colorFillSecondary: "#f6f6f5",
    fontFamily: 'Arimo, "Noto Sans SC", Arial, sans-serif',
    borderRadiusLG: 10,
  },
};

/** Scope the official Ant Design theme to the conversation, including its portals. */
export function LandingChatProvider({ children }: { children: ReactNode }) {
  const { i18n } = useTranslation();
  const chinese = i18n.resolvedLanguage === "zh-CN";
  return <XProvider locale={chinese ? CHINESE_LOCALE : ENGLISH_LOCALE}
    theme={CHAT_THEME}><App className="h-full min-h-0 min-w-0">{children}</App></XProvider>;
}
