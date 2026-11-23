// Logical backups of the isolated test databases. Platform-owned SQLite tables stay outside the fixture.
const quote=name=>'"'+name.replaceAll('"','""')+'"';
const catalog="SELECT name,type,sql FROM sqlite_master WHERE type IN ('table','trigger') AND name NOT GLOB 'sqlite_*' AND name NOT GLOB '_cf*' AND name NOT GLOB '__cf*' ORDER BY rowid";
async function snapshot(read) {
  const tables=[],triggers=[];
  for(const item of await read(catalog)){
    if(item.type==="trigger"){triggers.push(item);continue;}
    const name=quote(item.name);
    const fields=(await read("PRAGMA table_xinfo("+name+")")).filter(col=>!col.hidden).map(col=>col.name);
    const columns=fields.map(quote);
    const rows=await read("SELECT "+columns.join(",")+" FROM "+name);
    tables.push({name,columns,values:rows.map(row=>fields.map(field=>row[field]).map(v=>v instanceof ArrayBuffer?{bytes:[...new Uint8Array(v)]}:v))});
  }
  return {tables,triggers};
}
function restore({tables,triggers},statement) {
  const writes=[statement("PRAGMA defer_foreign_keys=ON")];
  for(const trigger of triggers)writes.push(statement("DROP TRIGGER "+quote(trigger.name)));
  for(const {name} of tables.toReversed())writes.push(statement("DELETE FROM "+name));
  for(const {name,columns,values} of tables){
    const sql="INSERT INTO "+name+"("+columns.join(",")+") VALUES("+columns.map(()=>"?").join(",")+")";
    for(const row of values)writes.push(statement(sql,...row.map(v=>v?.bytes?new Uint8Array(v.bytes).buffer:v)));
  }
  for(const trigger of triggers)writes.push(statement(trigger.sql));
  return writes;
}
export const backupD1=db=>snapshot(async sql=>(await db.prepare(sql).all()).results);
export const restoreD1=(db,image)=>db.batch(restore(image,(sql,...args)=>args.length?db.prepare(sql).bind(...args):db.prepare(sql)));
export const backupPi=storage=>snapshot(sql=>storage.sql.exec(sql).toArray());
export const restorePi=(storage,image)=>storage.transactionSync(()=>{restore(image,(sql,...args)=>storage.sql.exec(sql,...args).toArray());});
