import test from 'node:test';
import assert from 'node:assert/strict';
import { createCodebaseService } from '../src/codebaseService.js';

// The oracle is independent of the service and bound before each dispatch.
const binding = { project_id: 'p', source_id: 's', namespace: 'ns', policy_version: 'p1', chunk_version: 'c1', embedding_version: 'e1' };
const scope = { project_id: 'p', source_id: 's' };
function fixture() {
  let grants = 0, connects = 0, embeddings = 0, git = 0;
  let allowed = true;
  const pool = { async connect() {
    connects++;
    return { async query(sql) {
      if (sql === 'BEGIN' || sql === 'COMMIT' || sql === 'ROLLBACK') return { rows: [], rowCount: 0 };
      if (sql.startsWith('/*scope_lock*/')) return { rows: [], rowCount: 0 };
      throw new Error('unexpected SQL');
    }, release() {} };
  } };
  const chroma = { async createCollection() {}, async getCollection() {}, async deleteCollection() {} };
  const service = createCodebaseService({ pool, chroma,
    async resolveGrant(principal, requested) { grants++; return allowed && principal === 'reader' && requested.project_id === 'p' && requested.source_id === 's' ? structuredClone(binding) : null; },
    gitBridge: { async prepare() { git++; throw new Error('unavailable'); }, async readBlob() { git++; throw new Error('unavailable'); } },
    async embedChunk() { embeddings++; return [1]; }, async embedQuery() { embeddings++; return [1]; }
  });
  return { service, counts: () => ({ grants, connects, embeddings, git }), revoke: () => { allowed = false; } };
}
function code(expected) { return e => { assert.equal(e.code, expected); assert.equal(e.message, expected === 'INVALID' ? 'Invalid request' : expected === 'DENIED' ? 'Access denied' : 'Service unavailable'); return true; }; }

test('empty status and query report unknown freshness without embedding', async () => {
  const f = fixture();
  assert.deepEqual(await f.service.status('reader', scope), { status: 'not_indexed', commit: null, generation: null, freshness: 'unknown' });
  assert.deepEqual(await f.service.query('reader', scope, { query_text: 'find', limit: 1 }), { status: 'not_indexed', commit: null, generation: null, rows: [], freshness: 'unknown' });
  assert.equal(f.counts().embeddings, 0);
});

test('malformed boundary inputs are rejected before any dependency', async () => {
  const f = fixture();
  for (const q of [{ query_text: '', limit: 1 }, { query_text: 'x', limit: 0 }, { query_text: '\ud800', limit: 1 }, { query_text: 'x', limit: 1, extra: true }]) {
    await assert.rejects(f.service.query('reader', scope, q), code('INVALID'));
  }
  await assert.rejects(f.service.status('reader', { ...scope, extra: 1 }), code('INVALID'));
  assert.deepEqual(f.counts(), { grants: 0, connects: 0, embeddings: 0, git: 0 });
});

test('unknown and revoked grants never reach storage or Git', async () => {
  const f = fixture();
  await assert.rejects(f.service.sync('unknown', scope), code('DENIED'));
  f.revoke();
  await assert.rejects(f.service.status('reader', scope), code('DENIED'));
  assert.equal(f.counts().connects, 0);
  assert.equal(f.counts().git, 0);
});

test('dependency failure is sanitized and releases the sync lock', async () => {
  const f = fixture();
  await assert.rejects(f.service.sync('reader', scope), code('HOLD'));
  await assert.rejects(f.service.sync('reader', scope), code('HOLD'));
  assert.equal(f.counts().git, 2);
});

// Recovery proof: reuse the already qualified B2 synthetic storage fixture, without changing production adapters.
import { createHash } from 'node:crypto';
const clone = structuredClone;
const digest = value => createHash('sha256').update(canonical(value)).digest('hex');
function canonical(v) {
  if (Array.isArray(v)) return '[' + v.map(canonical).join(',') + ']';
  if (v !== null && typeof v === 'object') return '{'+Object.keys(v).sort().map(k=>JSON.stringify(k)+':'+canonical(v[k])).join(',')+'}';
  return JSON.stringify(v);
}
const integrationBinding = {project_id:'p1',source_id:'s1',namespace:'p1-s1',policy_version:'p1',chunk_version:'c1',embedding_version:'e1'};
const scopeKey = p => JSON.stringify(p.slice(0,3));
const file = (path,text) => {const bytes=Buffer.from(text);return {path,blob_sha:createHash('sha1').update('blob '+bytes.length+'\0').update(bytes).digest('hex'),size:bytes.length}};
const emptyDelta = {added:[],changed:[],deleted:[]};
function storageFixture() {
  let state={scopes:new Map(),stages:new Map(),payloads:new Map()}, chain=Promise.resolve(), seq=0, allowed=true, calls=0, queries=0;
  let loseAck=false, losePromotionAck=false, failUpload=false, failCreate=false, corruptGet=false, wireShort=false, corruptVector=false, onQuery=null;
  const blobs=new Map(), collections=new Map([['omnimem',new Map([['legacy',{text:'legacy'}]])]]);
  const response = rows=>({rows:clone(rows),rowCount:rows.length});
  const pool={async connect(){
    let unlock, current, released=false, promoted=false;
    const client={async query(sql,p=[]){
      queries++;
      if(sql==='BEGIN'){let prior=chain; chain=new Promise(r=>unlock=r);await prior;current=clone(state);return response([])}
      assert(current,'query outside transaction');
      if(sql==='ROLLBACK'){current=null;unlock();return response([])}
      if(sql==='COMMIT'){state=current;current=null;unlock();if(loseAck||(losePromotionAck&&promoted)){loseAck=false;losePromotionAck=false;throw Error('lost commit ACK')}return response([])}
      const tag=/^\/\*([a-z_]+)\*\//.exec(sql)?.[1];assert(tag,'unknown SQL '+sql);
      let k=scopeKey(p), row;
      switch(tag){
        case 'scope_insert': if(!current.scopes.has(k))current.scopes.set(k,{project_id:p[0],source_id:p[1],namespace:p[2],active_stage_id:null,active_generation:null,active_manifest_digest:null,active_snapshot:null});return response([]);
        case 'scope_lock': row=current.scopes.get(k);return response(row?[row]:[]);
        case 'stage_insert': assert(current.scopes.has(k));assert(!current.stages.has(p[3]));current.stages.set(p[3],{project_id:p[0],source_id:p[1],namespace:p[2],stage_id:p[3],collection_name:p[4],generation:p[5],manifest_digest:p[6],manifest:JSON.parse(p[7]),owner_id:p[8],status:'writing',sealed_receipt:null});return {rows:[],rowCount:1};
        case 'stage_lock': row=current.stages.get(p[3]);return response(row&&scopeKey([row.project_id,row.source_id,row.namespace])===k?[row]:[]);
        case 'payload_insert': if(!current.payloads.has(p[0]))current.payloads.set(p[0],{stage_id:p[0],payload:Uint8Array.from(p[1]),sha256:p[2]});return response([]);
        case 'payload_get': row=current.payloads.get(p[0]);return response(row?[row]:[]);
        case 'seal': row=current.stages.get(p[3]);if(!row||row.status!=='writing'||row.owner_id!==p[4])return response([]);row.status='sealed';row.sealed_receipt=JSON.parse(p[5]);return {rows:[],rowCount:1};
        case 'retire': row=current.stages.get(p[3]);if(!row||row.status!=='active')return response([]);row.status='retired';return {rows:[],rowCount:1};
        case 'promote': row=current.stages.get(p[3]);if(!row||row.status!=='sealed'||row.owner_id!==p[4])return response([]);row.status='active';return {rows:[],rowCount:1};
        case 'pointer': promoted=true; row=current.scopes.get(k);if(!row)return response([]);Object.assign(row,{active_stage_id:p[3],active_generation:p[4],active_manifest_digest:p[5],active_snapshot:JSON.parse(p[6])});return {rows:[],rowCount:1};
        case 'discarding': case 'discarded': row=current.stages.get(p[3]);if(!row||row.owner_id!==p[4]||(tag==='discarding'?!['writing','sealed'].includes(row.status):row.status!=='discarding'))return response([]);row.status=tag;return {rows:[],rowCount:1};
        default:throw Error('SQL '+tag);
      }
    },release(){assert(!released);released=true;if(current){current=null;unlock()}}};
    return client;
  }};
  function col(name) {
    const m=collections.get(name);if(!m)throw Error('missing collection');
    return {async upsert({ids,documents,embeddings,metadatas}){assert(ids.length<=128);if(failUpload)throw Error('upload fault');
      ids.forEach((id,i)=>m.set(id,{id,text:documents[i],vector:embeddings[i].map(Math.fround),metadata:clone(metadatas[i])}));
    },async count(){return m.size},async get({ids,where,limit=128,offset=0}) {
      let rows=[...m.values()].filter(r=>(!ids||ids.includes(r.id))&&(!where||r.metadata.path===where.path)).slice(offset,offset+limit);
      rows=clone(rows);if(corruptGet&&rows.length)rows[0].metadata.commit='f'.repeat(40);
      if(wireShort)for(const r of rows)r.vector=r.vector.map(n=>Number(n.toPrecision(8)));
      if(corruptVector&&rows.length)rows[0].vector[0]+=0.01;
      return {ids:rows.map(r=>r.id),documents:rows.map(r=>r.text),metadatas:rows.map(r=>r.metadata),embeddings:rows.map(r=>r.vector)};
    },async query({queryEmbeddings,nResults}){
      assert.equal(queryEmbeddings.length,1);const rows=[...m.values()].slice(0,nResults);
      if(onQuery)await onQuery();
      return {ids:[rows.map(r=>r.id)],documents:[rows.map(r=>r.text)],metadatas:[rows.map(r=>r.metadata)],distances:[rows.map(()=>0.25)]};
    }};
  }
  const chroma={async createCollection({name,metadata}){assert.match(name,/^omgit_[a-f0-9]{32}$/);assert.equal(metadata['hnsw:space'],'cosine');assert(!collections.has(name));collections.set(name,new Map());if(failCreate)throw Error('create ACK lost');return col(name)},
    async getCollection({name}){return col(name)},async deleteCollection({name}){assert(name!=='omnimem');assert(collections.delete(name))}};
  const deps={pool,chroma,authorize:async(b)=>allowed&&b.project_id!=='denied',readBlob:async(b,f)=>blobs.get(f.blob_sha),embed:async()=>{calls++;return [0.1,1/3]}};
  const store=()=>createCodebaseStorage(deps);
  function req(entries,delta=null,b=integrationBinding){
    const files=Object.entries(entries).sort(([a],[c])=>a<c?-1:1).map(([path,text])=>{const f=file(path,text);blobs.set(f.blob_sha,Buffer.from(text));return f});
    const v=(++seq).toString(16).padStart(40,'0');
    return {binding:b,manifest:{project_id:b.project_id,source_id:b.source_id,namespace:b.namespace,commit:v,tree:v,files},delta};
  }
  const active=(b=integrationBinding)=>state.scopes.get(scopeKey([b.project_id,b.source_id,b.namespace]));
  const stages=()=>[...state.stages.values()];
  return {pool,chroma,blobs,store,req,active,stages,collections,calls:()=>calls,queries:()=>queries,
    revoke:()=>allowed=false,allow:()=>allowed=true,failUpload:v=>failUpload=v,failCreate:v=>failCreate=v,corruptGet:v=>corruptGet=v,wireShort:v=>wireShort=v,corruptVector:v=>corruptVector=v,
    loseAck:()=>loseAck=true,losePromotionAck:()=>losePromotionAck=true,onQuery:f=>onQuery=f};
}
function integrated() {
  const f=storageFixture(), grants=new Map(), ready=new Map();
  const gkey=b=>JSON.stringify([b.project_id,b.source_id]);
  const defaultScope={project_id:integrationBinding.project_id,source_id:integrationBinding.source_id};
  grants.set(gkey(defaultScope),integrationBinding);
  let prepareHook=null, blobHook=null, queryHook=null, readCount=0, chunkCount=0, queryCount=0, gitCount=0;
  const service=createCodebaseService({pool:f.pool,chroma:f.chroma,
    resolveGrant:async(principal,s,op)=>{const b=grants.get(gkey(s));return b&&(principal==='writer'||(principal==='reader'&&op==='read'))?clone(b):null},
    gitBridge:{
      prepare:async(principal,s,prior)=>{gitCount++;if(prepareHook)await prepareHook(principal,s,prior);const r=ready.get(gkey(s));assert(r);if(prior&&prior.commit===r.manifest.commit)return {...clone(r),delta:null};return clone(r)},
      readBlob:async(principal,s,manifest,path,blob_sha)=>{readCount++;if(blobHook)await blobHook();assert(manifest.files.some(x=>x.path===path&&x.blob_sha===blob_sha));return f.blobs.get(blob_sha)}
    },
    embedChunk:async()=>{chunkCount++;return [0.1,1/3]},
    embedQuery:async()=>{queryCount++;if(queryHook)await queryHook();return [0.1,1/3]}
  });
  return {f,service,defaultScope,grants,
    set:(entries,delta=null,b=integrationBinding)=>{const r=f.req(entries,delta,b);ready.set(gkey(b),r);return r},
    approve:b=>grants.set(gkey(b),b),revoke:b=>grants.delete(gkey(b)),prepareHook:x=>prepareHook=x,blobHook:x=>blobHook=x,queryHook:x=>queryHook=x,
    counts:()=>({readCount,chunkCount,queryCount,gitCount})};
}
const sQuery=(h,s=h.defaultScope)=>h.service.query('reader',s,{query_text:'find',limit:50});
const sSync=(h,s=h.defaultScope)=>h.service.sync('writer',s);
test('real B1/B2 composition commits pinned manifest and exposes source provenance',async()=>{
  const h=integrated(),p=h.set({'a.js':'alpha'}),r=await sSync(h);
  assert.equal(r.status,'committed');assert.equal(r.commit,p.manifest.commit);
  assert.deepEqual(r.receipt,h.f.active().active_snapshot.receipt);
  assert.deepEqual(await h.service.status('reader',h.defaultScope),{status:'indexed',commit:r.commit,generation:r.generation,freshness:'unknown'});
  const q=await sQuery(h);assert.equal(q.status,'ok');assert.equal(q.commit,r.commit);assert.equal(q.generation,r.generation);
  assert.equal(q.rows[0].text,'alpha');assert.equal(q.rows[0].metadata.path,'a.js');assert.equal(q.rows[0].metadata.blob_sha,p.manifest.files[0].blob_sha);
  assert.equal(h.counts().chunkCount,1);
});
test('incremental add edit delete uses actual durable storage and reuses unchanged vectors',async()=>{
  const h=integrated();await sSyncAfter(h,{'a.js':'alpha','b.js':'old','c.js':'gone'});
  const before=h.counts();h.set({'a.js':'alpha','b.js':'short','d.js':'new'},{added:['d.js'],changed:['b.js'],deleted:['c.js']});
  await sSync(h);assert.equal(h.counts().chunkCount-before.chunkCount,2);assert.equal(h.counts().readCount-before.readCount,2);
  assert.deepEqual((await sQuery(h)).rows.map(x=>x.text).sort(),['alpha','new','short']);
});
async function sSyncAfter(h,entries){h.set(entries);return sSync(h)}
test('unchanged commit is noop without reads or embeddings',async()=>{
  const h=integrated(),r=await sSyncAfter(h,{'a.js':'alpha'}),before=h.counts();
  const again=await sSync(h);assert.equal(again.status,'noop');assert.deepEqual(again.receipt,r.receipt);
  assert.equal(h.counts().chunkCount,before.chunkCount);assert.equal(h.counts().readCount,before.readCount);
});
test('separate projects and sources cannot mix; read grant cannot sync',async()=>{
  const h=integrated(),b2={...integrationBinding,project_id:'p2',namespace:'p2-s1'},b3={...integrationBinding,source_id:'s2',namespace:'p1-s2'};
  for(const [b,t] of [[integrationBinding,'one'],[b2,'two'],[b3,'three']]){h.approve(b);h.set({'a.js':t},null,b);await sSync(h,{project_id:b.project_id,source_id:b.source_id})}
  for(const [b,t] of [[integrationBinding,'one'],[b2,'two'],[b3,'three']])assert.deepEqual((await sQuery(h,{project_id:b.project_id,source_id:b.source_id})).rows.map(r=>r.text),[t]);
  const count=h.f.queries();await assert.rejects(h.service.sync('reader',h.defaultScope),code('DENIED'));
  await assert.rejects(h.service.status('writer',{project_id:'foreign',source_id:'s1'}),code('DENIED'));assert.equal(h.f.queries(),count);
});
test('revocation during blob read prevents promotion and returns denied',async()=>{
  const h=integrated();const prev=await sSyncAfter(h,{'a.js':'alpha'});
  h.set({'a.js':'changed'},{added:[],changed:['a.js'],deleted:[]});h.blobHook(()=>h.revoke(integrationBinding));
  await assert.rejects(sSync(h),code('DENIED'));assert.equal(h.f.active().active_generation,prev.generation);
  h.approve(integrationBinding);assert.equal((await sQuery(h)).rows[0].text,'alpha');
});
test('bad delta and upload fault preserve prior pointer',async()=>{
  const h=integrated(),prev=await sSyncAfter(h,{'a.js':'alpha'});
  h.set({'a.js':'changed'},{added:[],changed:[],deleted:[]});await assert.rejects(sSync(h),code('HOLD'));assert.equal(h.f.active().active_generation,prev.generation);
  h.set({'a.js':'changed'},{added:[],changed:['a.js'],deleted:[]});h.f.failUpload(true);
  await assert.rejects(sSync(h),code('HOLD'));h.f.failUpload(false);assert.equal(h.f.active().active_generation,prev.generation);
});
test('overlapping sync for same scope is held and no duplicate Git prepare',async()=>{
  const h=integrated();h.set({'a.js':'alpha'});let entered,release;const started=new Promise(r=>entered=r),block=new Promise(r=>release=r);
  h.prepareHook(async()=>{entered();await block});const first=sSync(h);await started;
  try{await assert.rejects(sSync(h),code('HOLD'));assert.equal(h.counts().gitCount,1)}finally{release()}
  assert.equal((await first).status,'committed');
});
test('lost promotion acknowledgement returns HOLD, readback and retry resolve noop',async()=>{
  const h=integrated();h.set({'a.js':'alpha'});h.f.losePromotionAck();await assert.rejects(sSync(h),code('HOLD'));
  const r=await h.service.status('reader',h.defaultScope);assert.equal(r.status,'indexed');assert.equal((await sSync(h)).status,'noop');assert.equal(h.counts().chunkCount,1);
});
test('query rejects pointer change after query embedding rather than mixing generations',async()=>{
  const h=integrated();await sSyncAfter(h,{'a.js':'alpha'});
  h.set({'a.js':'changed'},{added:[],changed:['a.js'],deleted:[]});
  h.queryHook(async()=>{h.queryHook(null);await sSync(h)});
  await assert.rejects(sQuery(h),code('HOLD'));assert.equal((await sQuery(h)).rows[0].text,'changed');
});
test('binding changes during embedding fail-closed; old pointer remains',async()=>{
  const h=integrated();await sSyncAfter(h,{'a.js':'alpha'});
  h.queryHook(()=>h.approve({...integrationBinding,policy_version:'p2'}));
  await assert.rejects(sQuery(h),code('DENIED'));h.approve(integrationBinding);
  h.queryHook(null);assert.equal((await sQuery(h)).rows[0].text,'alpha');
});
test('private revision job does not index a moved Git tip',async()=>{
 const h=integrated(),old=h.set({'a.js':'old'}),next=h.set({'a.js':'next'});
 const n=h.counts();const result=await h.service.syncExpected('writer',h.defaultScope,{binding:old.binding,commit:old.manifest.commit});
 assert.equal(result.status,'superseded');assert.equal(result.commit,next.manifest.commit);
 assert.equal(h.counts().chunkCount,n.chunkCount);assert.equal(h.counts().readCount,n.readCount);
 assert.equal((await h.service.status('reader',h.defaultScope)).status,'not_indexed');
 const saved=await h.service.syncExpected('writer',h.defaultScope,{binding:next.binding,commit:next.manifest.commit});
 assert.equal(saved.commit,next.manifest.commit);assert.equal(saved.status,'committed');
});
