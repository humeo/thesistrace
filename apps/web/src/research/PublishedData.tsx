import {useState} from "react";
import {useInfiniteQuery,useQuery} from "@tanstack/react-query";
import {useTranslation} from "../i18n";
import {Button} from "../components/ui/button";
import {Input} from "../components/ui/input";
import {request} from "./workspace-request";

type Coverage={available_from:string;available_to:string;published_through:string|null;known_gaps:{from:string;to:string}[]};
type Entry={id:string;name:string;summary:string;detail?:{unit:string;known_at:string;coverage:Coverage|null}};
type Page={items:Entry[];next_cursor:string|null};
type Dataset={data_ref:string|null;coverage:Coverage|null};

function Fields({version}:{version:string}) {
  const {t}=useTranslation("projects");
  const [search,setSearch]=useState("");
  const [q,setQ]=useState("");
  const [selected,setSelected]=useState("");
  const base="/api/catalog/entries?";
  const pages=useInfiniteQuery({queryKey:["data-fields",version,q],initialPageParam:null as string|null,
    queryFn:({pageParam,signal})=>{
      const params=new URLSearchParams({kinds:"field",data_ref:version});
      if(q) params.set("q",q);
      if(pageParam) params.set("cursor",pageParam);
      return request<Page>(base+params,signal);
    },getNextPageParam:page=>page.next_cursor ?? undefined});
  const details=useQuery({queryKey:["data-field",version,selected],enabled:!!selected,
    queryFn:({signal})=>request<Page>(base+new URLSearchParams({ids:selected,kinds:"field",data_ref:version}),signal)});
  const field=details.data?.items[0], info=field?.detail;
  return <section className="space-y-4">
    <form className="flex max-w-xl gap-2" onSubmit={e=>{e.preventDefault();setQ(search.trim());setSelected("");}}>
      <Input aria-label={t("fieldSearch")} value={search} onChange={e=>setSearch(e.target.value)} maxLength={256}/>
      <Button variant="outline">{t("fieldSearch")}</Button>
    </form>
    {pages.isError && <p role="alert">{t("recordError")}</p>}
    {pages.isPending && <p role="status">{t("loading")}</p>}
    <ul>{pages.data?.pages.flatMap(p=>p.items).map(item=><li key={item.id}><Button size="sm" variant="link"
      onClick={()=>setSelected(item.id)}>{item.name} <code>{item.id}</code></Button></li>)}</ul>
    {pages.data?.pages[0]?.items.length===0 && <p>{t("noFields")}</p>}
    {pages.hasNextPage && <Button variant="outline" disabled={pages.isFetchingNextPage} onClick={()=>void pages.fetchNextPage()}>{t("moreFields")}</Button>}
    {selected && details.isPending && <p role="status">{t("loading")}</p>}
    {details.isError && <p role="alert">{t("recordError")}</p>}
    {field && info && <section className="space-y-2 border-t pt-3"><h2>{field.name} <code>{field.id}</code></h2><p>{field.summary}</p>
      <dl className="grid grid-cols-[auto_1fr] gap-x-4"><dt>{t("fieldUnit")}</dt><dd>{info.unit}</dd>
        <dt>{t("fieldKnown")}</dt><dd>{info.known_at}</dd><dt>{t("fieldCoverage")}</dt>
        <dd>{info.coverage ? info.coverage.available_from+" – "+info.coverage.available_to : t("noCoverage")}</dd>
        {info.coverage && <><dt>{t("completeThrough")}</dt><dd>{info.coverage.published_through ?? "—"}</dd>
          <dt>{t("knownGaps")}</dt><dd>{info.coverage.known_gaps.map(g=>g.from+" – "+g.to).join(", ") || t("noGaps")}</dd></>}</dl></section>}
  </section>;
}

export function PublishedData() {
  const {t}=useTranslation("projects");
  const overview=useQuery({queryKey:["data-overview"],queryFn:({signal})=>request<Dataset>("/api/data",signal)});
  return <section className="space-y-4"><h1 className="text-xl">{t("data")}</h1>
    {overview.isPending ? <p role="status">{t("loading")}</p> : overview.isError ? <p role="alert">{t("recordError")}</p> :
      overview.data.data_ref ? <><p>{t("snapshot")} <code>{overview.data.data_ref}</code></p>
        <p>{t("completeThrough")} {overview.data.coverage?.published_through ?? "—"}</p>
        <Fields key={overview.data.data_ref} version={overview.data.data_ref}/></> : <p>{t("noCoverage")}</p>}</section>;
}
