import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { syncCodebase } from '../src/codebaseSync.js';
import { createCodebaseStorage, CODEBASE_STORAGE_SCHEMA } from '../src/codebaseStorage.js';

const clone = structuredClone;
const digest = value => createHash('sha256').update(canonical(value)).digest('hex');
function canonical(v) {
  if (Array.isArray(v)) return '[' + v.map(canonical).join(',') + ']';
  if (v !== null && typeof v === 'object') return '{'+Object.keys(v).sort().map(k=>JSON.stringify(k)+':'+canonical(v[k])).join(',')+'}';
  return JSON.stringify(v);
}
const binding = {project_id:'p1',source_id:'s1',namespace:'p1-s1',policy_version:'p1',chunk_version:'c1',embedding_version:'e1'};
const scopeKey = p => JSON.stringify(p.slice(0,3));
const file = (path,text) => {const bytes=Buffer.from(text);return {path,blob_sha:createHash('sha1').update('blob '+bytes.length+'\0').update(bytes).digest('hex'),size:bytes.length}};
const emptyDelta = {added:[],changed:[],deleted:[]};
function fixture() {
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
    const m=collections.get(name);if(!m)throw Object.assign(Error('missing collection'),{status:404});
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
  function req(entries,delta=null,b=binding){
    const files=Object.entries(entries).sort(([a],[c])=>a<c?-1:1).map(([path,text])=>{const f=file(path,text);blobs.set(f.blob_sha,Buffer.from(text));return f});
    const v=(++seq).toString(16).padStart(40,'0');
    return {binding:b,manifest:{project_id:b.project_id,source_id:b.source_id,namespace:b.namespace,commit:v,tree:v,files},delta};
  }
  const active=(b=binding)=>state.scopes.get(scopeKey([b.project_id,b.source_id,b.namespace]));
  const stages=()=>[...state.stages.values()];
  return {store,req,active,stages,collections,payloads:()=>state.payloads,calls:()=>calls,queries:()=>queries,
    revoke:()=>allowed=false,allow:()=>allowed=true,failUpload:v=>failUpload=v,failCreate:v=>failCreate=v,corruptGet:v=>corruptGet=v,wireShort:v=>wireShort=v,corruptVector:v=>corruptVector=v,
    loseAck:()=>loseAck=true,losePromotionAck:()=>losePromotionAck=true,onQuery:f=>onQuery=f};
}
const sync=(f,r)=>syncCodebase(r,f.store().createPorts());
const query=(f,b=binding)=>f.store().queryActive(b,{vector:[0.1,1/3],limit:50});
function beginArgs(r){const manifest_digest=digest(r.manifest);return {manifest:r.manifest,manifest_digest,generation:digest({binding:r.binding,commit:r.manifest.commit,manifest_digest})}}
test('initial publication and restart use the persisted pointer and receipt',async()=>{
  const f=fixture(),r=f.req({'a.js':'alpha'}), first=await sync(f,r);assert.equal(first.status,'committed');
  assert.match(CODEBASE_STORAGE_SCHEMA,/sealed_receipt/);
  const a=await f.store().createPorts().readActive(binding);assert.deepEqual(a.receipt,first.receipt);
  assert.equal((await sync(f,r)).status,'noop');assert.equal(f.calls(),1);
  assert.equal((await query(f)).rows[0].text,'alpha');
});
test('incremental add change delete and shortening reuse unchanged vectors',async()=>{
  const f=fixture();await sync(f,f.req({'a.js':'alpha','b.js':'x'.repeat(1700),'c.js':'gone'}));const prev=f.calls();
  const next=f.req({'a.js':'alpha','b.js':'short','d.js':'new'},{added:['d.js'],changed:['b.js'],deleted:['c.js']});
  await sync(f,next);assert.equal(f.calls()-prev,2);
  assert.deepEqual((await query(f)).rows.map(r=>r.text).sort(),['alpha','new','short']);
  assert.equal(f.stages().filter(s=>s.status==='retired').length,1);assert(f.collections.has('omnimem'));
});
test('projects and independent sources in one project are isolated',async()=>{
  const f=fixture(), b2={...binding,project_id:'p2',namespace:'p2-s1'},b3={...binding,source_id:'s2',namespace:'p1-s2'};
  for(const [b,t] of [[binding,'one'],[b2,'two'],[b3,'three']])await sync(f,f.req({'same.js':t},null,b));
  for(const [b,t] of [[binding,'one'],[b2,'two'],[b3,'three']])assert.deepEqual((await query(f,b)).rows.map(r=>r.text),[t]);
});
test('empty generation is visible, old collections are not deleted',async()=>{
  const f=fixture();await sync(f,f.req({'a.js':'a'}));await sync(f,f.req({}, {added:[],changed:[],deleted:['a.js']}));
  assert.deepEqual((await query(f)).rows,[]);assert.equal(f.collections.size,3);assert(f.collections.has('omnimem'));
});
test('upload and readback faults preserve the old active snapshot',async()=>{
  const f=fixture();await sync(f,f.req({'a.js':'a'}));const old=clone(f.active());const r=f.req({'a.js':'b'},{added:[],changed:['a.js'],deleted:[]});
  f.failUpload(true);await assert.rejects(sync(f,r));f.failUpload(false);assert.deepEqual(f.active(),old);
  f.corruptGet(true);await assert.rejects(sync(f,r));f.corruptGet(false);assert.deepEqual(f.active(),old);
});
test('two owned sealed candidate stages race; only one CAS can publish',async()=>{
  const f=fixture(),r1=f.req({}),r2=f.req({}),p1=f.store().createPorts(),p2=f.store().createPorts();
  async function prepare(r,p){const a=beginArgs(r),s=await p.beginStage(binding,a);await p.upsert(binding,{...s,rows:[]});await p.inspectStage(binding,s);
    return {...s,expected_generation:null,expected_manifest_digest:null,next:{...a,binding,receipt:{generation:a.generation,manifest_digest:a.manifest_digest,rows_digest:digest([]),chunk_count:0}}}}
  const [a,b]=await Promise.all([prepare(r1,p1),prepare(r2,p2)]);
  const result=await Promise.all([p1.compareAndSwap(binding,a),p2.compareAndSwap(binding,b)]);
  assert.deepEqual([...result].sort(),[false,true]);assert.equal(f.stages().filter(s=>s.status==='active').length,1);
});
test('lost commit acknowledgement never destroys promoted stage; retry noops',async()=>{
  const f=fixture(),r=f.req({}),p=f.store().createPorts(),a=beginArgs(r),s=await p.beginStage(binding,a);
  await p.upsert(binding,{...s,rows:[]});await p.inspectStage(binding,s);
  const next={...a,binding,receipt:{generation:a.generation,manifest_digest:a.manifest_digest,rows_digest:digest([]),chunk_count:0}};
  f.loseAck();await assert.rejects(p.compareAndSwap(binding,{...s,expected_generation:null,expected_manifest_digest:null,next}));
  assert.equal(f.active().active_generation,a.generation);assert.equal(await p.stageStatus(binding,s),'active');
  assert.equal((await sync(f,r)).status,'noop');assert.equal(f.collections.size,2);
});
test('revocation and foreign-stage discard fail without accessing DB',async()=>{
  const f=fixture(),r=f.req({}),p=f.store().createPorts(),s=await p.beginStage(binding,beginArgs(r)),foreign=f.store().createPorts();
  assert.equal(await foreign.stageStatus(binding,s),'unknown');await assert.rejects(foreign.discardStage(binding,s));const count=f.queries();
  f.revoke();await assert.rejects(p.discardStage(binding,s));await assert.rejects(query(f));assert.equal(f.queries(),count);assert.equal(f.collections.size,2);
});
test('query revocation or concurrent pointer change after retrieval fails closed',async()=>{
  const f=fixture();await sync(f,f.req({'a.js':'a'}));
  f.onQuery(()=>f.revoke());await assert.rejects(query(f));f.allow();
  const b=f.req({'a.js':'b'},{added:[],changed:['a.js'],deleted:[]});
  f.onQuery(async()=>{f.onQuery(null);await sync(f,b)});await assert.rejects(query(f));
  assert.equal((await query(f)).rows[0].text,'b');
});
test('invalid input and corrupted readback are rejected',async()=>{
  const f=fixture();await sync(f,f.req({'a.js':'alpha'}));
  for(const vector of [[],[Infinity],[1e100],['1']])await assert.rejects(f.store().queryActive(binding,{vector,limit:1}));
  await assert.rejects(f.store().queryActive(binding,{vector:[1],limit:51}));
  f.corruptGet(true);await assert.rejects(query(f));f.corruptGet(false);
});
test('ambiguous stage creation survives restart; foreign invocation cannot delete it',async()=>{
  const f=fixture();await sync(f,f.req({'a.js':'a'}));const old=clone(f.active());const r=f.req({'a.js':'b'},{added:[],changed:['a.js'],deleted:[]});
  f.failCreate(true);await assert.rejects(sync(f,r));f.failCreate(false);
  assert.deepEqual(f.active(),old);const held=f.stages().find(s=>s.status==='writing');assert(held);
  const p=f.store().createPorts();assert.equal(await p.stageStatus(binding,{stage_id:held.stage_id}),'unknown');await assert.rejects(p.discardStage(binding,{stage_id:held.stage_id}));assert(f.collections.has(held.collection_name));
});
test('sealed stage cannot be altered or promoted with mismatched receipt',async()=>{
  const f=fixture(),r=f.req({}),p=f.store().createPorts(),a=beginArgs(r),s=await p.beginStage(binding,a);
  await p.upsert(binding,{...s,rows:[]});await p.inspectStage(binding,s);
  await assert.rejects(p.upsert(binding,{...s,rows:[]}));
  await assert.rejects(p.compareAndSwap(binding,{...s,expected_generation:null,expected_manifest_digest:null,next:{...a,binding,receipt:{generation:a.generation,manifest_digest:a.manifest_digest,chunk_count:1,rows_digest:digest([])}}}));
  assert.equal(f.active().active_stage_id,null);
});

test('corrupt pointer cannot establish inactivity or authorize deletion',async()=>{
  const f=fixture();await sync(f,f.req({'a.js':'a'}));const r=f.req({}),p=f.store().createPorts(),s=await p.beginStage(binding,beginArgs(r));
  f.active().active_stage_id=null; // broken authoritative pointer, remaining columns non-null
  await assert.rejects(p.stageStatus(binding,s));await assert.rejects(p.discardStage(binding,s));
  assert.equal(f.collections.size,3);
});
test('incremental lost ACK retry retains newly promoted data, without reembedding',async()=>{
  const f=fixture();await sync(f,f.req({'a.js':'a','b.js':'b'}));
  const r=f.req({'a.js':'a','c.js':'c'},{added:['c.js'],changed:[],deleted:['b.js']});
  f.losePromotionAck();await assert.rejects(sync(f,r));const n=f.calls(),total=f.collections.size;
  assert.equal((await sync(f,r)).status,'noop');assert.equal(f.calls(),n);assert.equal(f.collections.size,total);
  assert.deepEqual((await query(f)).rows.map(x=>x.text).sort(),['a','c']);
});
test('pagination handles more than 128 chunks and respects the query limit',async()=>{
  const f=fixture(),t='a'.repeat(720*129+100); await sync(f,f.req({'big.js':t}));
  const snap=await f.store().createPorts().readActive(binding);
  assert.equal(snap.receipt.chunk_count,130);
  const a=await f.store().createPorts().readUnchanged(binding,{generation:snap.generation,path:'big.js',blob_sha:snap.manifest.files[0].blob_sha});
  assert.equal(a.length,130);assert.deepEqual(a.map(r=>r.metadata.index),Array.from({length:130},(_,i)=>i));
  assert.equal((await f.store().queryActive(binding,{vector:[0.1,1/3],limit:3})).rows.length,3);
});
test('owned abandoned stage is discarded exactly once, never legacy or active',async()=>{
  const f=fixture();await sync(f,f.req({'a.js':'a'}));const p=f.store().createPorts(),s=await p.beginStage(binding,beginArgs(f.req({})));
  assert.equal(await p.stageStatus(binding,s),'owned_inactive');await p.discardStage(binding,s);
  assert.equal(await p.stageStatus(binding,s),'unknown');assert.equal(f.collections.size,2);
  assert.equal((await query(f)).rows[0].text,'a');
});

test('Chroma JSON shortest decimals round-trip to the original float32 receipt',async()=>{
  const f=fixture();f.wireShort(true);
  await sync(f,f.req({'a.js':'alpha'}));const a=await f.store().createPorts().readActive(binding);
  const rows=await f.store().createPorts().readUnchanged(binding,{generation:a.generation,path:'a.js',blob_sha:a.manifest.files[0].blob_sha});
  assert.deepEqual(rows[0].vector,[Math.fround(0.1),Math.fround(1/3)]);
  await sync(f,f.req({'a.js':'alpha','b.js':'beta'},{added:['b.js'],changed:[],deleted:[]}));
  assert.equal(f.calls(),2);assert.equal((await query(f)).rows.length,2);
  f.corruptVector(true);await assert.rejects(query(f));
});


test('rebuild active and retired revisions from durable bytes without embedding or changing pointer',async()=>{
 const f=fixture();await sync(f,f.req({'a.js':'old'}));const old=clone(f.active());
 await sync(f,f.req({'a.js':'new'},{added:[],changed:['a.js'],deleted:[]}));const current=clone(f.active()),n=f.calls();
 for(const id of [old.active_stage_id,current.active_stage_id]){
   const stage=f.stages().find(x=>x.stage_id===id);
   const before=clone([...f.collections.get(stage.collection_name).values()]);
   f.collections.delete(stage.collection_name);
   const receipt=await f.store().rebuildRevision(binding,{stage_id:id});
   assert.deepEqual(receipt,stage.sealed_receipt);
   assert.deepEqual([...f.collections.get(stage.collection_name).values()],before);
 }
 assert.deepEqual(f.active(),current);assert.equal(f.calls(),n);
 assert.equal((await query(f)).rows[0].text,'new');
});
test('legacy migration requires existing exact Chroma and cannot invent data',async()=>{
 const f=fixture();await sync(f,f.req({'a.js':'alpha'}));const id=f.active().active_stage_id,stage=f.stages().find(x=>x.stage_id===id);
 f.payloads().delete(id);const old=clone([...f.collections.get(stage.collection_name).values()]);
 await f.store().rebuildRevision(binding,{stage_id:id});assert(f.payloads().has(id));
 f.payloads().delete(id);f.collections.delete(stage.collection_name);
 await assert.rejects(f.store().rebuildRevision(binding,{stage_id:id}));
 assert.equal(f.collections.has(stage.collection_name),false);assert.equal(f.calls(),1);
});
test('payload or index corruption and wrong scope fail closed',async()=>{
 const f=fixture();await sync(f,f.req({'a.js':'a'}));const id=f.active().active_stage_id,stage=f.stages().find(x=>x.stage_id===id);
 const payload=f.payloads().get(id);payload.payload[0]^=1;
 await assert.rejects(f.store().rebuildRevision(binding,{stage_id:id}));payload.payload[0]^=1;
 f.corruptVector(true);await assert.rejects(f.store().rebuildRevision(binding,{stage_id:id}));f.corruptVector(false);
 await assert.rejects(f.store().rebuildRevision({...binding,project_id:'other'},{stage_id:id}));
 f.revoke();await assert.rejects(f.store().rebuildRevision(binding,{stage_id:id}));
 assert.equal(f.collections.has(stage.collection_name),true);assert.equal(f.calls(),1);
});
