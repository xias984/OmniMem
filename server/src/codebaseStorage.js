import { createHash, randomUUID } from 'node:crypto';

// Host-owned migration only. Runtime clients must have access exclusively to
// this schema and to the private stage collections, not a legacy global index.
export const CODEBASE_PAYLOAD_MIGRATION = `
CREATE TABLE IF NOT EXISTS om_codebase_payload (
 stage_id uuid PRIMARY KEY REFERENCES om_codebase_stage(stage_id),
 payload bytea NOT NULL, sha256 text NOT NULL,
 CHECK (octet_length(payload) BETWEEN 2 AND 67108864)
);
`;
export const CODEBASE_STORAGE_SCHEMA = `
CREATE TABLE IF NOT EXISTS om_codebase_scope (
 project_id text NOT NULL, source_id text NOT NULL, namespace text NOT NULL,
 active_stage_id uuid, active_generation text, active_manifest_digest text,
 active_snapshot jsonb,
 PRIMARY KEY (project_id, source_id, namespace),
 CHECK ((active_stage_id IS NULL AND active_generation IS NULL AND active_manifest_digest IS NULL AND active_snapshot IS NULL)
 OR (active_stage_id IS NOT NULL AND active_generation IS NOT NULL AND active_manifest_digest IS NOT NULL AND active_snapshot IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS om_codebase_stage (
 stage_id uuid PRIMARY KEY, project_id text NOT NULL, source_id text NOT NULL, namespace text NOT NULL,
 collection_name text NOT NULL UNIQUE, generation text NOT NULL, manifest_digest text NOT NULL,
 manifest jsonb NOT NULL, owner_id uuid NOT NULL,
 status text NOT NULL CHECK (status IN ('writing','sealed','active','retired','discarding','discarded')),
 sealed_receipt jsonb,
 FOREIGN KEY (project_id,source_id,namespace) REFERENCES om_codebase_scope(project_id,source_id,namespace)
);
`+CODEBASE_PAYLOAD_MIGRATION;

const SQL = Object.freeze({
  scopeInsert: '/*scope_insert*/ INSERT INTO om_codebase_scope(project_id,source_id,namespace) VALUES($1,$2,$3) ON CONFLICT DO NOTHING',
  scopeLock: '/*scope_lock*/ SELECT * FROM om_codebase_scope WHERE project_id=$1 AND source_id=$2 AND namespace=$3 FOR UPDATE',
  stageInsert: "/*stage_insert*/ INSERT INTO om_codebase_stage(project_id,source_id,namespace,stage_id,collection_name,generation,manifest_digest,manifest,owner_id,status) VALUES($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9,'writing')",
  stageLock: '/*stage_lock*/ SELECT * FROM om_codebase_stage WHERE project_id=$1 AND source_id=$2 AND namespace=$3 AND stage_id=$4 FOR UPDATE',
  payloadInsert: '/*payload_insert*/ INSERT INTO om_codebase_payload(stage_id,payload,sha256) VALUES($1,$2,$3) ON CONFLICT DO NOTHING',
  payloadGet: '/*payload_get*/ SELECT stage_id,payload,sha256 FROM om_codebase_payload WHERE stage_id=$1',
  seal: "/*seal*/ UPDATE om_codebase_stage SET status='sealed', sealed_receipt=$6::jsonb WHERE project_id=$1 AND source_id=$2 AND namespace=$3 AND stage_id=$4 AND owner_id=$5 AND status='writing'",
  retire: "/*retire*/ UPDATE om_codebase_stage SET status='retired' WHERE project_id=$1 AND source_id=$2 AND namespace=$3 AND stage_id=$4 AND status='active'",
  promote: "/*promote*/ UPDATE om_codebase_stage SET status='active' WHERE project_id=$1 AND source_id=$2 AND namespace=$3 AND stage_id=$4 AND owner_id=$5 AND status='sealed'",
  pointer: '/*pointer*/ UPDATE om_codebase_scope SET active_stage_id=$4,active_generation=$5,active_manifest_digest=$6,active_snapshot=$7::jsonb WHERE project_id=$1 AND source_id=$2 AND namespace=$3',
  discarding: "/*discarding*/ UPDATE om_codebase_stage SET status='discarding' WHERE project_id=$1 AND source_id=$2 AND namespace=$3 AND stage_id=$4 AND owner_id=$5 AND status IN ('writing','sealed')",
  discarded: "/*discarded*/ UPDATE om_codebase_stage SET status='discarded' WHERE project_id=$1 AND source_id=$2 AND namespace=$3 AND stage_id=$4 AND owner_id=$5 AND status='discarding'"
});
const LIMIT = 10000, BATCH = 128;
const scopeKeys = ['project_id','source_id','namespace'];
const bindingKeys = [...scopeKeys,'policy_version','chunk_version','embedding_version'];
const metadataKeys = [...scopeKeys,'commit','path','blob_sha','index'];
const identity = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const hex40 = /^[0-9a-f]{40}$/, hex64 = /^[0-9a-f]{64}$/;
function requireValue(ok, message='Invalid codebase storage state') { if (!ok) throw new Error(message); }
function exact(value, keys) {
  requireValue(value && Object.getPrototypeOf(value)===Object.prototype &&
    Object.keys(value).sort().join('\0')===[...keys].sort().join('\0'), 'Invalid object shape');
}
function canonical(value) {
  if (value===null || typeof value==='string' || typeof value==='boolean' ||
      (typeof value==='number' && Number.isFinite(value))) return JSON.stringify(value);
  if(Array.isArray(value))return '['+value.map(canonical).join(',')+']';
  requireValue(value && Object.getPrototypeOf(value)===Object.prototype,'Noncanonical value');
  return '{'+Object.keys(value).sort().map(k=>JSON.stringify(k)+':'+canonical(value[k])).join(',')+'}';
}
const digest = value => createHash('sha256').update(canonical(value)).digest('hex');
const equal = (a,b) => canonical(a)===canonical(b);
const keys = b => scopeKeys.map(k=>b[k]);
const collectionName = id => {requireValue(typeof id==='string'&&uuid.test(id),'Invalid stage id');return 'omgit_'+id.replaceAll('-','')};
const hash40=v=>typeof v==='string'&&hex40.test(v);
const hash64=v=>typeof v==='string'&&hex64.test(v);
const validPath=p=>typeof p==='string'&&p.length>0&&p.length<=4096&&!p.startsWith('/')&&!p.includes('\\')&&!/[\u0000-\u001f\u007f-\u009f\ud800-\udfff]/u.test(p)&&p.split('/').every(x=>x&&x!=='.'&&x!=='..');
function bindingValid(b){exact(b,bindingKeys);requireValue(bindingKeys.every(k=>typeof b[k]==='string'&&identity.test(b[k])),'Invalid binding')}
function manifestValid(b,m) {
  exact(m,[...scopeKeys,'commit','tree','files']);requireValue(scopeKeys.every(k=>m[k]===b[k])&&hash40(m.commit)&&hash40(m.tree)&&Array.isArray(m.files)&&m.files.length<=LIMIT,'Invalid manifest');
  let prior=null;for(const f of m.files){exact(f,['path','blob_sha','size']);requireValue(validPath(f.path)&&hash40(f.blob_sha)&&Number.isSafeInteger(f.size)&&f.size>=0&&f.size<=1048576&&(prior===null||prior<f.path),'Invalid manifest file');prior=f.path}
}
function generationValid(b,g,h,m) {
  manifestValid(b,m);requireValue(hash64(g)&&hash64(h)&&digest(m)===h&&digest({binding:b,commit:m.commit,manifest_digest:h})===g,'Invalid generation');
}
function receiptValid(r,g,h){exact(r,['generation','manifest_digest','chunk_count','rows_digest']);requireValue(r.generation===g&&r.manifest_digest===h&&Number.isInteger(r.chunk_count)&&r.chunk_count>=0&&r.chunk_count<=LIMIT&&hash64(r.rows_digest),'Invalid receipt')}
function vector(v, stored=false) {
  requireValue(Array.isArray(v)&&v.length>0&&v.length<=LIMIT&&v.every(n=>typeof n==='number'&&Number.isFinite(n)),'Invalid vector');
  const rounded=v.map(Math.fround);requireValue(rounded.every(Number.isFinite),'Vector float32 overflow');
  if(stored)requireValue(v.every((n,i)=>n===rounded[i]),'Unexpected persisted precision');
  return rounded;
}
function rowValid(b,m,files,r) {
  exact(r,['id','text','vector','metadata']);exact(r.metadata,metadataKeys);
  const x=r.metadata,f=files.get(x.path);
  requireValue(f&&scopeKeys.every(k=>x[k]===b[k])&&x.commit===m.commit&&x.blob_sha===f.blob_sha&&Number.isInteger(x.index)&&x.index>=0&&x.index<LIMIT&&typeof r.text==='string'&&r.text.length>0&&Array.from(r.text).length<=800&&!/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f-\u009f\ud800-\udfff]/u.test(r.text),'Invalid chunk provenance');
  requireValue(r.id===digest({...Object.fromEntries(scopeKeys.map(k=>[k,b[k]])),path:f.path,blob_sha:f.blob_sha,index:x.index,policy_version:b.policy_version,chunk_version:b.chunk_version,embedding_version:b.embedding_version}),'Invalid chunk id');vector(r.vector,true);
}
const ordered = rows => [...rows].sort((a,b)=>a.id<b.id?-1:a.id>b.id?1:0);
const receiptFor=(s,rows)=>({generation:s.generation,manifest_digest:s.manifest_digest,chunk_count:rows.length,rows_digest:digest(ordered(rows))});
function validateRows(b,m,rows){
  requireValue(Array.isArray(rows)&&rows.length<=LIMIT,'Row limit');const files=new Map(m.files.map(f=>[f.path,f]));
  const seen=new Set();let dim=null;
  for(const r of rows){rowValid(b,m,files,r);requireValue(!seen.has(r.id),'Duplicate row');seen.add(r.id);dim??=r.vector.length;requireValue(dim===r.vector.length,'Dimension mismatch')}
}
const PAYLOAD_LIMIT=64*1024*1024;
const hashBytes=raw=>createHash('sha256').update(raw).digest('hex');
function exactPayload(rows){
  let size=2;const packed=ordered(rows).map(r=>{
    const v=vector(r.vector,true);
    const raw=Buffer.alloc(v.length*4);
    // Canonical existing receipt normalizes signed zero.
    v.forEach((n,i)=>raw.writeFloatBE(n===0?0:n,i*4));
    const entry=canonical({...r,vector:raw.toString('hex')});
    size+=Buffer.byteLength(entry)+1;requireValue(size<=PAYLOAD_LIMIT,'Durable payload limit');
    return entry;
  });
  const result=Buffer.from('['+packed.join(',')+']','utf8');
  requireValue(result.length<=PAYLOAD_LIMIT,'Durable payload limit');
  return result;
}
function decodePayload(value,b,t){
  requireValue(value&&value.stage_id===t.stage_id&&value.payload instanceof Uint8Array&&value.payload.length<=PAYLOAD_LIMIT,'Payload unavailable');
  const raw=Buffer.from(value.payload);
  requireValue(hashBytes(raw)===value.sha256,'Payload digest mismatch');
  const packed=JSON.parse(raw.toString('utf8'));requireValue(Array.isArray(packed)&&packed.length<=LIMIT,'Invalid payload');
  const rows=packed.map(r=>{
    requireValue(typeof r.vector==='string'&&/^[a-f0-9]+$/.test(r.vector)&&r.vector.length%8===0&&r.vector.length<=LIMIT*8,'Invalid vector bytes');
    const buf=Buffer.from(r.vector,'hex');
    return {...r,vector:Array.from({length:buf.length/4},(_,i)=>buf.readFloatBE(i*4))};
  });
  validateRows(b,t.manifest,rows);
  requireValue(exactPayload(rows).equals(raw),'Noncanonical payload');
  return rows;
}
async function one(c,sql,p){const result=await c.query(sql,p);requireValue(Array.isArray(result.rows)&&result.rows.length<=1,'Nonunique database row');return result.rows[0]??null}
async function update(c,sql,p){requireValue((await c.query(sql,p)).rowCount===1,'Invalid transition')}
function stageValid(b,s,id){
  requireValue(s&&s.stage_id===id&&s.collection_name===collectionName(id)&&scopeKeys.every(k=>s[k]===b[k]),'Invalid stage');
  generationValid(b,s.generation,s.manifest_digest,s.manifest);
}
function decodeGet(data){
  const cols=['ids','documents','embeddings','metadatas'];
  requireValue(data&&cols.every(k=>Array.isArray(data[k]))&&cols.every(k=>data[k].length===data.ids.length)&&data.ids.length<=BATCH,'Invalid Chroma readback');
  // Chroma stores float32, but its JSON wire representation can print shorter
  // decimals (e.g. 0.1 instead of the exact double expansion of float32).
  // Decode at the boundary, before any row/receipt validation. B1 embeds are
  // normalized before upload, so a changed float32 value still changes the hash.
  return data.ids.map((id,i)=>({id,text:data.documents[i],vector:vector(data.embeddings[i]),metadata:data.metadatas[i]}));
}
const include=['documents','embeddings','metadatas'];
async function readRows(col,b,m){
  const total=await col.count();requireValue(Number.isInteger(total)&&total>=0&&total<=LIMIT,'Invalid collection count');
  const rows=[];for(let offset=0;offset<total;offset+=BATCH){
    const limit=Math.min(BATCH,total-offset);
    const page=decodeGet(await col.get({limit,offset,include}));
    requireValue(page.length===limit,'Incomplete collection');rows.push(...page);
  }
  requireValue(await col.count()===total,'Collection changed during read');
  validateRows(b,m,rows);return ordered(rows);
}
export function createCodebaseStorage({pool,chroma,authorize,readBlob,embed}){
  requireValue(typeof pool?.connect==='function'&&typeof chroma?.createCollection==='function'&&typeof chroma?.getCollection==='function'&&typeof chroma?.deleteCollection==='function'&&typeof authorize==='function'&&typeof readBlob==='function'&&typeof embed==='function','Missing dependencies');
  async function allowed(b,op){bindingValid(b);requireValue(await authorize(clone(b),op)===true,'Codebase access denied')}
  async function tx(fn){
    const c=await pool.connect();let began=false, committing=false,error;
    try{await c.query('BEGIN');began=true;const result=await fn(c);committing=true;await c.query('COMMIT');return result}
    catch(e){error=e;if(began&&!committing){try{await c.query('ROLLBACK')}catch{/* outcome unknown; never reuse connection */}}throw e}
    finally{c.release(error)}
  }
  const scope=(c,b)=>one(c,SQL.scopeLock,keys(b));
  const stage=(c,b,id)=>one(c,SQL.stageLock,[...keys(b),id]);
  async function storedPayload(c,b,t){
    const row=await one(c,SQL.payloadGet,[t.stage_id]);
    return row?decodePayload(row,b,t):null;
  }
  async function savePayload(c,b,t,rows){
    const raw=exactPayload(rows);
    await c.query(SQL.payloadInsert,[t.stage_id,raw,hashBytes(raw)]);
    const back=await storedPayload(c,b,t);
    requireValue(back!==null&&exactPayload(back).equals(raw),'Immutable payload conflict');
    return back;
  }
  async function resolve(c,b,s){
    if(!s)return null;
    requireValue(scopeKeys.every(k=>s[k]===b[k]),'Scope mismatch');
    if(s.active_stage_id===null){
      requireValue(s.active_generation===null&&s.active_manifest_digest===null&&s.active_snapshot===null,'Incomplete pointer');return null;
    }
    const a=s.active_snapshot;
    exact(a,['generation','manifest','manifest_digest','binding','receipt']);
    bindingValid(a.binding);requireValue(equal(b,a.binding),'Configuration mismatch');
    generationValid(b,a.generation,a.manifest_digest,a.manifest);receiptValid(a.receipt,a.generation,a.manifest_digest);
    requireValue(s.active_generation===a.generation&&s.active_manifest_digest===a.manifest_digest,'Pointer mismatch');
    const t=await stage(c,b,s.active_stage_id);stageValid(b,t,s.active_stage_id);
    requireValue(t.status==='active'&&t.generation===a.generation&&t.manifest_digest===a.manifest_digest&&equal(t.manifest,a.manifest)&&equal(t.sealed_receipt,a.receipt),'Corrupt active stage');
    return {snapshot:a,stage:t};
  }
  async function active(b,op){
    await allowed(b,op);
    return tx(async c=>{const a=await resolve(c,b,await scope(c,b));await allowed(b,op);return a});
  }
  async function stillActive(b,a,op){
    const current=await active(b,op);requireValue(current&&current.stage.stage_id===a.stage.stage_id&&equal(current.snapshot,a.snapshot),'Active generation changed');
    await allowed(b,op);
  }
  const getCol=s=>chroma.getCollection({name:collectionName(s.stage_id)});
  function createPorts(){
    const owner=randomUUID(), owned=new Set();
    function ownerKnown(id){collectionName(id);requireValue(owned.has(id),'Foreign stage')}
    async function inStage(b,id,op,fn){
      await allowed(b,op);ownerKnown(id);
      return tx(async c=>{
        const s=await scope(c,b);requireValue(s,'Missing scope');
        const t=await stage(c,b,id);stageValid(b,t,id);requireValue(t.owner_id===owner,'Foreign stage');
        return fn(c,s,t);
      });
    }
    return {
      async readActive(b){return (await active(b,'readActive'))?.snapshot??null},
      async beginStage(b,request){
        await allowed(b,'beginStage');exact(request,['generation','manifest_digest','manifest']);
        const {generation,manifest_digest,manifest}=request;generationValid(b,generation,manifest_digest,manifest);
        const id=randomUUID(),name=collectionName(id);
        await tx(async c=>{
          await c.query(SQL.scopeInsert,keys(b));requireValue(await scope(c,b),'Missing scope');
          await update(c,SQL.stageInsert,[...keys(b),id,name,generation,manifest_digest,JSON.stringify(manifest),owner]);await allowed(b,'beginStage');
        });
        // No deletion or retry if create succeeded but acknowledgement was lost.
        await allowed(b,'beginStage');await chroma.createCollection({name,metadata:{'hnsw:space':'cosine'}});
        await tx(async c=>{requireValue(await scope(c,b),'Missing scope');const t=await stage(c,b,id);stageValid(b,t,id);requireValue(t.status==='writing'&&t.owner_id===owner,'Stage changed');await allowed(b,'beginStage')});
        owned.add(id);return {stage_id:id};
      },
      async readBlob(b,r){await allowed(b,'readBlob');const value=await readBlob(clone(b),clone(r));await allowed(b,'readBlob');return value},
      async embed(b,r){await allowed(b,'embed');const value=vector(await embed(clone(b),clone(r)));await allowed(b,'embed');return value},
      async readUnchanged(b,{generation,path,blob_sha}){
        const a=await active(b,'readUnchanged');requireValue(a&&a.snapshot.generation===generation,'Active generation changed');
        const m=a.snapshot.manifest,f=m.files.find(f=>f.path===path);requireValue(f&&f.blob_sha===blob_sha,'Wrong source blob');
        const col=await getCol(a.stage);
        // Query by verified path; B1 recomputes the receipt over every file.
        const count=await col.count();requireValue(Number.isInteger(count)&&count>=0&&count<=LIMIT,'Invalid collection count');
        const rows=[];for(let offset=0;offset<count;offset+=BATCH){
          const page=decodeGet(await col.get({where:{path},limit:BATCH,offset,include}));rows.push(...page);
          requireValue(rows.length<=count,'Readback overflow');if(page.length<BATCH)break;
        }
        validateRows(b,m,rows);requireValue(rows.every(r=>r.metadata.path===path&&r.metadata.blob_sha===blob_sha),'Wrong path');
        await stillActive(b,a,'readUnchanged');return rows.sort((a,b)=>a.metadata.index-b.metadata.index);
      },
      async upsert(b,{stage_id,rows}){
        return inStage(b,stage_id,'upsert',async(c,s,t)=>{
          requireValue(t.status==='writing'&&s.active_stage_id!==stage_id,'Stage not writable');
          validateRows(b,t.manifest,rows);const col=await getCol(t);
          const old=await readRows(col,b,t.manifest);const all=[...old,...rows];validateRows(b,t.manifest,all);
          for(let offset=0;offset<rows.length;offset+=BATCH){
            const page=rows.slice(offset,offset+BATCH);await allowed(b,'upsert');
            await col.upsert({ids:page.map(r=>r.id),documents:page.map(r=>r.text),embeddings:page.map(r=>r.vector),metadatas:page.map(r=>r.metadata)});
          }
          await allowed(b,'upsert');
        });
      },
      async inspectStage(b,{stage_id}){
        return inStage(b,stage_id,'inspectStage',async(c,s,t)=>{
          requireValue(t.status==='writing'&&s.active_stage_id!==stage_id,'Stage not inspectable');
          const rows=await readRows(await getCol(t),b,t.manifest),receipt=receiptFor(t,rows);
          await allowed(b,'inspectStage');await savePayload(c,b,t,rows);await update(c,SQL.seal,[...keys(b),stage_id,owner,JSON.stringify(receipt)]);
          await allowed(b,'inspectStage');return {rows,manifest_digest:t.manifest_digest};
        });
      },
      async compareAndSwap(b,{stage_id,expected_generation,expected_manifest_digest,next}){
        return inStage(b,stage_id,'compareAndSwap',async(c,s,t)=>{
          exact(next,['generation','manifest','manifest_digest','binding','receipt']);requireValue(equal(next.binding,b),'Binding mismatch');
          generationValid(b,next.generation,next.manifest_digest,next.manifest);receiptValid(next.receipt,next.generation,next.manifest_digest);
          requireValue(t.status==='sealed'&&t.generation===next.generation&&t.manifest_digest===next.manifest_digest&&equal(t.manifest,next.manifest)&&equal(t.sealed_receipt,next.receipt),'Invalid sealed stage');
          const payload=await storedPayload(c,b,t);
          requireValue(payload!==null&&equal(receiptFor(t,payload),next.receipt),'Durable payload not sealed');
          requireValue((expected_generation===null&&expected_manifest_digest===null)||(hash64(expected_generation)&&hash64(expected_manifest_digest)),'Invalid expected pointer');
          const old=await resolve(c,b,s);
          if((old?.snapshot.generation??null)!==expected_generation||(old?.snapshot.manifest_digest??null)!==expected_manifest_digest)return false;
          requireValue(s.active_stage_id!==stage_id,'Already active');
          if(old)await update(c,SQL.retire,[...keys(b),old.stage.stage_id]);
          await update(c,SQL.promote,[...keys(b),stage_id,owner]);
          await update(c,SQL.pointer,[...keys(b),stage_id,next.generation,next.manifest_digest,JSON.stringify(next)]);
          await allowed(b,'compareAndSwap');return true;
        });
      },
      async stageStatus(b,{stage_id}){
        await allowed(b,'stageStatus');collectionName(stage_id);if(!owned.has(stage_id))return 'unknown';
        return tx(async c=>{
          const s=await scope(c,b);if(!s)return 'unknown';
          await resolve(c,b,s);
          const t=await stage(c,b,stage_id);if(!t||t.owner_id!==owner)return 'unknown';stageValid(b,t,stage_id);
          await allowed(b,'stageStatus');
          if(s.active_stage_id===stage_id&&t.status==='active'){await resolve(c,b,s);return 'active'}
          if(s.active_stage_id!==stage_id&&['writing','sealed'].includes(t.status))return 'owned_inactive';
          return 'unknown';
        });
      },
      async discardStage(b,{stage_id}){
        const name=await inStage(b,stage_id,'discardStage',async(c,s,t)=>{
          await resolve(c,b,s);
          requireValue(s.active_stage_id!==stage_id&&['writing','sealed'].includes(t.status),'Cannot discard stage');
          await allowed(b,'discardStage');await update(c,SQL.discarding,[...keys(b),stage_id,owner]);return collectionName(stage_id);
        });
        await allowed(b,'discardStage');await chroma.deleteCollection({name});
        await inStage(b,stage_id,'discardStage',async(c,s,t)=>{
          await resolve(c,b,s);
          requireValue(s.active_stage_id!==stage_id&&t.status==='discarding','Cannot finalize discard');
          await allowed(b,'discardStage');await update(c,SQL.discarded,[...keys(b),stage_id,owner]);
        });
        owned.delete(stage_id);
      }
    };
  }
  // Private operator/host repair, not an ordinary query. Never change active
  // pointer, re-embed, delete collections, or overwrite a conflicting chunk.
  async function rebuildRevision(b,{stage_id}){
    await allowed(b,'rebuildRevision');collectionName(stage_id);
    return tx(async c=>{
      const sc=await scope(c,b);requireValue(sc,'Missing scope');
      const current=await resolve(c,b,sc);
      const t=await stage(c,b,stage_id);stageValid(b,t,stage_id);
      requireValue((t.status==='active'&&current?.stage.stage_id===stage_id)||t.status==='retired','Revision not published');
      receiptValid(t.sealed_receipt,t.generation,t.manifest_digest);
      let rows=await storedPayload(c,b,t),col;
      try{col=await getCol(t)}catch(e){
        // Only a positively identified absent collection permits creation.
        if(e?.status!==404&&e?.name!=='ChromaNotFoundError')throw e;
        requireValue(rows!==null&&equal(receiptFor(t,rows),t.sealed_receipt),'No verified durable payload');
        await allowed(b,'rebuildRevision');
        col=await chroma.createCollection({name:collectionName(stage_id),metadata:{'hnsw:space':'cosine'}});
      }
      const existing=await readRows(col,b,t.manifest);
      if(rows===null){
        // One-time additive legacy migration requires the exact original
        // collection and immutable sealed receipt; never invent embeddings.
        requireValue(equal(receiptFor(t,existing),t.sealed_receipt),'Legacy receipt mismatch');
        await allowed(b,'rebuildRevision');rows=await savePayload(c,b,t,existing);
      }
      requireValue(equal(receiptFor(t,rows),t.sealed_receipt),'Durable receipt mismatch');
      const expected=new Map(rows.map(r=>[r.id,r]));
      for(const r of existing)requireValue(expected.has(r.id)&&exactPayload([expected.get(r.id)]).equals(exactPayload([r])),'Conflicting existing chunk');
      const present=new Set(existing.map(r=>r.id)),missing=rows.filter(r=>!present.has(r.id));
      for(let offset=0;offset<missing.length;offset+=BATCH){
        const page=missing.slice(offset,offset+BATCH);await allowed(b,'rebuildRevision');
        await col.upsert({ids:page.map(r=>r.id),documents:page.map(r=>r.text),embeddings:page.map(r=>r.vector),metadatas:page.map(r=>r.metadata)});
      }
      const actual=await readRows(col,b,t.manifest);
      requireValue(exactPayload(actual).equals(exactPayload(rows)),'Rebuild readback mismatch');
      await allowed(b,'rebuildRevision');return t.sealed_receipt;
    });
  }
  async function queryActive(b,request){
    await allowed(b,'queryActive');exact(request,['vector','limit']);
    const v=vector(request.vector);requireValue(Number.isInteger(request.limit)&&request.limit>=1&&request.limit<=50,'Invalid query limit');
    const a=await active(b,'queryActive');if(!a)return null;
    const col=await getCol(a.stage),stored=await readRows(col,b,a.snapshot.manifest);
    requireValue(equal(receiptFor(a.stage,stored),a.snapshot.receipt),'Active collection receipt mismatch');
    requireValue(!stored.length||stored[0].vector.length===v.length,'Query dimension mismatch');
    let rows=[];
    if(stored.length){
      await allowed(b,'queryActive');
      const nResults=Math.min(request.limit,stored.length);
      const response=await col.query({queryEmbeddings:[v],nResults,include:['documents','metadatas','distances']});
      const cols=['ids','documents','metadatas','distances'];
      requireValue(cols.every(k=>Array.isArray(response?.[k])&&response[k].length===1&&Array.isArray(response[k][0])&&response[k][0].length===nResults),'Invalid query result');
      const byId=new Map(stored.map(r=>[r.id,r])),seen=new Set();
      rows=response.ids[0].map((id,i)=>{
        const st=byId.get(id),distance=response.distances[0][i],text=response.documents[0][i],metadata=response.metadatas[0][i];
        requireValue(st&&!seen.has(id)&&st.text===text&&equal(st.metadata,metadata)&&typeof distance==='number'&&Number.isFinite(distance),'Invalid search match');seen.add(id);
        return {id,text,metadata,distance};
      });
    }
    await stillActive(b,a,'queryActive');return {generation:a.snapshot.generation,commit:a.snapshot.manifest.commit,rows};
  }
  return {createPorts,queryActive,rebuildRevision};
}
function clone(v){return structuredClone(v)}
