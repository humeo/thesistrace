import { useMutation } from "@tanstack/react-query";
import { useRef } from "react";
import { useNavigate } from "react-router";
import { Button } from "../components/ui/button";
import { useTranslation } from "../i18n";
import { chatLink, projectApi, standalone } from "./console-navigation";
import { request } from "./workspace-request";

export function PrepareFactorBacktest({resultRef,threadUrl,onPrepared}:{
  resultRef:string; threadUrl?:string; onPrepared?:()=>Promise<unknown>
}) {
  const {t}=useTranslation("projects");
  const navigate=useNavigate();
  const key=useRef(crypto.randomUUID());
  const prepare=useMutation({mutationFn:async()=>{
    const path=threadUrl ?? projectApi(standalone);
    return request<{id:string}>(path+"/factor-backtests",undefined,"POST",{result_ref:resultRef,request_id:key.current});
  },onSuccess:async reply=>{
    key.current=crypto.randomUUID();
    if(threadUrl)await onPrepared?.();
    else navigate(chatLink(undefined,reply.id));
  }});
  return <div className="space-y-2">
    <Button type="button" size="sm" variant="outline" disabled={prepare.isPending} onClick={()=>prepare.mutate()}>{t("factorBacktest")}</Button>
    {prepare.isError && <p role="alert">{t("error")}</p>}
  </div>;
}
