import {z} from "zod";

// The compute node persists canonical Decimal text and UTC datetimes with Python's microsecond precision.
const price=z.string().regex(/^(?:[1-9]\d*(?:\.\d*[1-9])?|0\.\d*[1-9])$/);
const utc=z.string().datetime().refine(value=>{
  const time=/^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{6}))?Z$/.exec(value);
  return !!time && !value.startsWith("0000-") && time[2]!=="000000" &&
    Number.isFinite(Date.parse(value)) && new Date(value).toISOString().slice(0,19)===time[1];
});
const day=z.string().date();
const snapshot=z.object({
  format:z.literal("thesistrace-benchmark-snapshot"),version:z.literal(2),
  contract_version:z.literal("tushare-csi300-price-index-daily-v2"),
  benchmark:z.object({id:z.literal("csi300-price-index-open"),display_name:z.literal("沪深300"),
    ts_code:z.literal("399300.SZ"),kind:z.literal("price_index"),coordinate:z.literal("open")}).strict(),
  source:z.object({provider:z.literal("tushare"),api_name:z.literal("index_daily"),
    fields:z.tuple([z.literal("open"),z.literal("close")])}).strict(),
  published_at:utc,
  coverage:z.object({start_session:z.literal("2010-01-04"),end_session:day,session_count:z.number().int().positive()}).strict(),
  levels:z.array(z.object({session:day,open_level:price,close_level:price.nullable()}).strict()).nonempty(),
}).strict();

export function validBenchmark(document,through,sessions) {
  if(!snapshot.safeParse(document).success)return false;
  const {coverage,levels}=document;
  if(coverage.start_session!==levels[0].session || coverage.end_session!==through ||
    coverage.end_session!==levels.at(-1).session || coverage.session_count!==levels.length)return false;
  const covered=new Set();
  for(const [index,level] of levels.entries()){
    if(index && level.session<=levels[index-1].session)return false;
    covered.add(level.session);
  }
  return sessions.every(session=>covered.has(session));
}
