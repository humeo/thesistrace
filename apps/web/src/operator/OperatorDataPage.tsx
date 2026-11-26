import { useEffect,useRef,useState } from "react";
import { useInfiniteQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { request, RequestFailure } from "../research/workspace-request";
import { i18n, useTranslation } from "../i18n";
import { formatNumber } from "../i18n/format";
import { CalendarDateField } from "../components/layout/CalendarDateField";
import { Page, PageContent, PageHeader } from "../components/layout/Page";
import { Collapsible, CollapsibleTrigger, CollapsibleContent } from "../components/ui/collapsible";
import { Button } from "../components/ui/button";
import { Badge } from "../components/ui/badge";
import { Alert, AlertDescription } from "../components/ui/alert";
import { operatorDataClasses as styles } from "./operatorDataClasses";

import { OperatorConsoleNavigation } from "./OperatorConsoleNavigation";
import { OperatorDatasetRefreshDialog } from "./OperatorDatasetRefreshDialog";
import {
  isDatasetRefreshIdempotencyKey,
  type DatasetRefreshOperation,
  type DatasetRefreshRequest,
} from "./operatorMutationClient";

type DatasetRefreshFieldErrors = Readonly<{
  asOf: string | null;
  idempotencyKey: string | null;
}>;

const noFieldErrors: DatasetRefreshFieldErrors = {
  asOf: null,
  idempotencyKey: null,
};

type RefreshStage = {phase:string; status:string; observation_through_session:string; counts?:Record<string,number>};
type PublishedOperation = {
  idempotency_key:string; as_of:string; phase:string|null; status:string; base_ref:string|null;
  data_ref:string|null; failure_code:string|null; stages:Record<string,RefreshStage>;
};
type OperationsPage = {head:{data_ref:string|null}; operations:PublishedOperation[]; next_cursor:string|null};

export function OperatorDataPage() {
  const {t}=useTranslation("operator");
  const {t:workspace}=useTranslation("projects");
  const queries=useQueryClient();
  const trigger=useRef<HTMLButtonElement>(null);
  const restoreFocus=useRef(false);
  const [asOf,setAsOf]=useState("");
  const [confirmation,setConfirmation]=useState<DatasetRefreshRequest|null>(null);
  const [fieldErrors,setFieldErrors]=useState(noFieldErrors);
  const [retryKeys]=useState(()=>new Map<string,string>());
  const history=useInfiniteQuery({
    queryKey:["operational-data"],
    initialPageParam:"",
    queryFn:({pageParam,signal})=>request<OperationsPage>("/api/operator/data/status"+(pageParam?"?"+new URLSearchParams({cursor:pageParam}):""),signal),
    getNextPageParam:page=>page.next_cursor ?? undefined,
    refetchInterval:query=>query.state.data?.pages.some(page=>page.operations.some(item=>["accepted","running"].includes(item.status))) ? 5000:false,
  });
  const change=useMutation({
    mutationFn:async({suffix,body}:{suffix:string;body:Record<string,string>})=>{
      const path="/api/operator/data/refreshes/";
      try {return await request<PublishedOperation>(path+suffix,undefined,"POST",body);}
      catch(error){
        if(error instanceof RequestFailure && error.status<500) throw error;
        const key=body.new_idempotency_key ?? body.idempotency_key ?? body.source_idempotency_key;
        const query=new URLSearchParams({idempotency_key:key,as_of:body.as_of ?? body.target});
        const receipt=await request<PublishedOperation>(path+"dataset?"+query);
        if(suffix==="cancel" && receipt.status!=="cancelled") throw error;
        return receipt;
      }
    },
    onSuccess:async ()=>{
      restoreFocus.current=confirmation!==null;
      setConfirmation(null);
      await Promise.all([queries.invalidateQueries({queryKey:["operational-data"]}),queries.invalidateQueries({queryKey:["data-overview"]})]);
    },
  });
  useEffect(()=>{
    if(restoreFocus.current && !confirmation && !change.isPending) {
      restoreFocus.current=false;
      trigger.current?.focus();
    }
  },[confirmation,change.isPending]);
  function reviewRefresh(){
    const idempotencyKey=suggestDatasetRefreshKey(new Date());
    const errors=datasetRefreshFieldErrors(asOf,idempotencyKey);
    setFieldErrors(errors);
    if(!errors.asOf && !errors.idempotencyKey) setConfirmation({asOf:datasetRefreshAsOfForDate(asOf),idempotencyKey});
  }
  function action(suffix:"retry"|"cancel",operation:PublishedOperation){
    const body:Record<string,string>={kind:"dataset",target:operation.as_of,source_idempotency_key:operation.idempotency_key};
    if(suffix==="retry"){
      if(!retryKeys.has(operation.idempotency_key))retryKeys.set(operation.idempotency_key,suggestDatasetRefreshKey(new Date()));
      body.new_idempotency_key=retryKeys.get(operation.idempotency_key)!;
    }
    change.mutate({suffix,body});
  }
  if(history.error instanceof RequestFailure && [401,403].includes(history.error.status))return <p role="status">{t("data.common.notFound")}</p>;
  return <PageContent><Page role="region" aria-label={t("data.common.pageLabel")} className={styles.page}>
    <PageHeader variant="console" title={t("data.common.title")}/>
    <OperatorConsoleNavigation current="data"/>
        <section aria-labelledby="operator-market-refresh-heading" className={styles.section}>
          <header className={styles.sectionHeader}>
            <div>
              <h2 id="operator-market-refresh-heading">{t("data.dataset.title")}</h2>
            </div>
          </header>
          <form
            className={styles.marketForm}
            onSubmit={(event) => {
              event.preventDefault();
              reviewRefresh();
            }}
          >
            <CalendarDateField
              id="operator-market-as-of"
              label={t("data.common.asOf")}
              openLabel={t("data.dataset.openAsOfCalendar")}
              value={asOf}
              minimum={null}
              maximum={new Date().toLocaleDateString("en-CA", { timeZone: "Asia/Shanghai" })}
              error={fieldErrors.asOf === null ? undefined : fieldErrors.asOf === "selectedAsOfInvalid" ? t("data.dataset.selectedAsOfInvalid") : t("data.dataset.asOfInvalid")}
              errorId="operator-market-as-of-error"
              help={t("data.dataset.asOfHelp")}
              helpId="operator-market-as-of-help"
              disabled={confirmation !== null || change.isPending}

              required
              onChange={(value) => {
                setAsOf(value);
                setFieldErrors(noFieldErrors);
              }}
            />
            {!change.isError ? null : (
              <Alert variant="destructive" role="alert"><AlertDescription>{t("data.common.unavailable")}</AlertDescription></Alert>
            )}
            <footer>
              <Button disabled={confirmation !== null || change.isPending} ref={trigger} type="submit">{t("data.common.reviewRefresh")}</Button>
            </footer>
          </form>
        </section>


    {confirmation && <OperatorDatasetRefreshDialog request={confirmation} submitting={change.isPending}
      error={change.error} onDismiss={()=>{if(!change.isPending)setConfirmation(null);}}
      onSubmit={async()=>{try {await change.mutateAsync({suffix:"dataset",body:{as_of:confirmation.asOf,idempotency_key:confirmation.idempotencyKey}});}catch{/* The dialog displays the mutation error. */}}}/>}
    {history.isError && <Alert variant="destructive"><AlertDescription>{t("data.common.unavailable")} <Button onClick={()=>void history.refetch()}>{workspace("retry")}</Button></AlertDescription></Alert>}
    {history.data && <section className="space-y-3">
      <p>{workspace("snapshot")} <code>{history.data.pages[0].head.data_ref ?? "—"}</code></p>
      {history.data.pages.flatMap(page=>page.operations).map(op=><article key={op.idempotency_key} className={styles.section}>
        <h2><time>{op.as_of}</time></h2><p><code>{op.idempotency_key}</code> · <span role="status">{op.status}</span></p>
        {op.data_ref && <p>{workspace("snapshot")} <code>{op.data_ref}</code></p>}
        {op.failure_code && <p role="alert">{op.failure_code}</p>}
        {Object.values(op.stages).map(stage=><Collapsible key={stage.phase}><CollapsibleTrigger render={<Button variant="ghost" size="sm" />}>{stage.phase} · {stage.status}</CollapsibleTrigger><CollapsibleContent>
          <p>{workspace("completeThrough")} {stage.observation_through_session}</p>
          <dl>{Object.entries(stage.counts ?? {}).map(([name,count])=><div key={name}><dt>{name}</dt><dd>{formatNumber(count)}</dd></div>)}</dl></CollapsibleContent></Collapsible>)}
        {["accepted","running"].includes(op.status) && <Button disabled={change.isPending} onClick={()=>action("cancel",op)}>{workspace("cancelUpdate")}</Button>}
        {["failed","cancelled"].includes(op.status) && <Button disabled={change.isPending} onClick={()=>action("retry",op)}>{workspace("retry")}</Button>}
      </article>)}
      {history.hasNextPage && <Button onClick={()=>void history.fetchNextPage()}>{workspace("moreUpdates")}</Button>}
    </section>}
  </Page></PageContent>;
}

export function DatasetRefreshReceipt({
  operation,
  pollError,
}: Readonly<{
  operation: DatasetRefreshOperation;
  pollError: boolean;
}>) {
  const { t } = useTranslation("operator");
  const presentation = refreshPresentation(operation);
  return (
    <section
      aria-labelledby="operator-market-refresh-status"
      className={styles.receipt} data-tone={presentation.tone}
    >
      <header aria-atomic="true" aria-live="polite" role="status">
        <div>
          <p className={styles.eyebrow}>{t("data.dataset.latest")}</p>
          <h2 id="operator-market-refresh-status">{presentation.title}</h2>
        </div>
        <Badge variant={presentation.tone === "failed" ? "destructive" : presentation.tone === "published" ? "default" : "secondary"}>{presentation.label}</Badge>
      </header>
      <p>{presentation.description}</p>
      <ol aria-label={t("data.dataset.stages")} className="flex flex-wrap gap-4">
        {(["market", "financial", "industry", "publication"] as const).map((stage) => {
          const complete = stage === "publication" ? operation.status === "succeeded" : operation.completedStages.includes(stage);
          const active = operation.phase === stage || (stage === "market" && operation.phase === "benchmark");
          return <li key={stage} className="flex items-center gap-2">
            <span>{stage === "publication" ? t("data.dataset.publication") : t(`data.status.${stage}`)}</span>
            <Badge variant={active && operation.status === "failed" ? "destructive" : complete ? "default" : "secondary"}>
              {complete ? t(stage === "publication" ? "data.common.published" : "data.dataset.prepared")
                : active ? t(operation.status === "failed" ? "data.common.failed" : "data.common.running") : t("data.dataset.waiting")}
            </Badge>
          </li>;
        })}
      </ol>
      <dl>
        <div><dt>{t("data.common.idempotencyKey")}</dt><dd><code>{operation.idempotencyKey}</code></dd></div>
        <div><dt>{t("data.common.asOf")}</dt><dd><time>{operation.asOf}</time></dd></div>
        <div><dt>{t("data.common.attempts")}</dt><dd>{formatNumber(operation.attemptCount)}</dd></div>
        <div>
          <dt>{t("data.common.dataThrough")}</dt>
          <dd>{operation.dataThroughSession ?? t("data.common.notPublished")}</dd>
        </div>
        <div>
          <dt>{t("data.common.lastRefresh")}</dt>
          <dd>{operation.lastRefreshAt ?? t("data.common.notCompleted")}</dd>
        </div>
        <div>
          <dt>{t("data.common.failure")}</dt>
          <dd><code>{operation.failureCode ?? operation.lastFailureCode ?? t("data.common.none")}</code></dd>
        </div>
      </dl>
      {pollError ? (
        <Alert variant="destructive" role="alert"><AlertDescription>{t("data.common.statusUnavailable")}</AlertDescription></Alert>
      ) : null}
    </section>
  );
}

function refreshPresentation(operation: DatasetRefreshOperation): Readonly<{
  description: string;
  label: string;
  title: string;
  tone: string;
}> {
  if (operation.status === "cancelled") {
    return { description: i18n.t("operator:data.dataset.cancelledDescription"),
      label: i18n.t("operator:data.status.cancelled"), title: i18n.t("operator:data.status.cancelled"), tone: "unchanged" };
  }
  if (operation.status === "accepted") {
    return {
      description: i18n.t("operator:data.dataset.acceptedDescription"),
      label: i18n.t("operator:data.common.accepted"),
      title: i18n.t("operator:data.dataset.acceptedTitle"),
      tone: "pending",
    };
  }
  if (operation.status === "running") {
    return {
      description: i18n.t("operator:data.dataset.runningDescription"),
      label: i18n.t("operator:data.common.running"),
      title: i18n.t("operator:data.dataset.runningTitle"),
      tone: "running",
    };
  }
  if (operation.status === "failed") {
    return {
      description: i18n.t("operator:data.dataset.failedDescription"),
      label: i18n.t("operator:data.common.failed"),
      title: i18n.t("operator:data.dataset.failedTitle"),
      tone: "failed",
    };
  }
  if (operation.outcome === "published") {
    return {
      description: i18n.t("operator:data.dataset.publishedDescription"),
      label: i18n.t("operator:data.common.published"),
      title: i18n.t("operator:data.dataset.publishedTitle"),
      tone: "published",
    };
  }
  return {
    description: i18n.t("operator:data.dataset.unchangedDescription"),
    label: i18n.t("operator:data.common.noChange"),
    title: i18n.t("operator:data.dataset.unchangedTitle"),
    tone: "unchanged",
  };
}

function isTerminal(operation: DatasetRefreshOperation): boolean {
  return operation.status === "succeeded" || operation.status === "failed" || operation.status === "cancelled";
}

export function suggestDatasetRefreshKey(now: Date): string {
  return `dataset-${now.toISOString().replace(/\.\d{3}Z$/, "Z").replaceAll("-", "").replaceAll(":", "")}-${crypto.randomUUID()}`;
}

export function datasetRefreshAsOfForDate(date: string): string {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) return "";
  const parsed = new Date(`${date}T00:00:00Z`);
  if (Number.isNaN(parsed.valueOf()) || !parsed.toISOString().startsWith(date)) return "";
  return `${date}T18:00:00+08:00`;
}



const datasetRefreshKeyError = "keyInvalid";

function datasetRefreshFieldErrors(
  asOf: string,
  idempotencyKey: string,
): DatasetRefreshFieldErrors {
  const asOfCharacters = Array.from(asOf);
  return {
    asOf: asOfCharacters.length === 0
      || datasetRefreshAsOfForDate(asOf) === ""
      ? "asOfInvalid"
      : null,
    idempotencyKey: isDatasetRefreshIdempotencyKey(idempotencyKey)
      ? null
      : datasetRefreshKeyError,
  };
}
