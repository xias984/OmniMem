import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {mkdir,writeFile,readFile} from 'node:fs/promises';
import {join} from 'node:path';
import pg from '/driver/node_modules/pg/lib/index.js';
import {ChromaClient} from 'chromadb';
import {CODEBASE_STORAGE_SCHEMA,createCodebaseStorage} from '../src/codebaseStorage.js';
import {CODEBASE_QUEUE_SCHEMA,createCodebaseRevisionQueue} from '../src/codebaseRevisionQueue.js';
import {createConfiguredCodebaseHost} from '../src/codebaseHost.js';

const phase=process.argv[2],root='/lab',registry=join(root,'registry.json'),repo1=join(root,'one'),repo2=join(root,'two');
const {Pool}=pg;
const admin=new Pool({host:'pg',database:'omfixture',user:'omfixture_admin',password:'omfixture-admin-only',max:2,connectionTimeoutMillis:3000});
const pool=new Pool({host:'pg',database:'omfixture',user:'omfixture_app',password:'omfixture-app-only',max:5,connectionTimeoutMillis:3000});
const chroma=new ChromaClient({path:'http://chroma:8000'});
const s1={project_id:'p1',source_id:'s1'},s2={project_id:'p2',source_id:'s1'};
const src1={...s1,principal:'owner',ref_id:'main-v1'},src2={...s2,principal:'other',ref_id:'main-v1'};
const b1={...s1,namespace:'p1-s1',policy_version:'v1',chunk_version:'v1',embedding_version:'v1'};
const b2={...s2,namespace:'p2-s1',policy_version:'v1',chunk_version:'v1',embedding_version:'v1'};
let now=0,embeds=0,queries=0;
const mark=name=>console.log('CASE '+name+' PASS');
const git=(repo,...args)=>execFileSync('/usr/bin/git',['-C',repo,...args],{stdio:['ignore','pipe','pipe']}).toString().trim();
const commit=repo=>{git(repo,'add','-A');git(repo,'commit','-qm','next');return git(repo,'rev-parse','HEAD')};
async function init(repo,text){await mkdir(repo);git(repo,'init','-q','-b','main');git(repo,'config','user.name','Fixture');git(repo,'config','user.email','fixture@example.invalid');await mkdir(join(repo,'src'));await writeFile(join(repo,'src','a.py'),text);return commit(repo)}
const item=(binding,repo,who)=>({binding,repo,trusted_root:root,ref:'refs/heads/main',prefixes:['src'],extensions:['.py'],max_files:20,max_bytes:100000,read_profiles:[who],sync_profiles:[who]});
const registryDoc={schema:'omnimem.source-registry.v1',revision:1,sources:[item(b1,repo1,'owner'),item(b2,repo2,'other')]};
const events=new Map();
const auth=async(p,s)=>p===(s.project_id==='p1'?'owner':s.project_id==='p2'?'other':null);
const queue=createCodebaseRevisionQueue({pool,capacity:8,maxAttempts:3,retryMs:0});
const config={sources:[src1,src2],verifyReceipt:async id=>events.get(id)??null,clock:()=>now,intervalMs:1000,baseBackoffMs:1000,maxBackoffMs:4000,durableJobs:{capacity:8,maxAttempts:3,retryMs:0}};
async function host(){
 return createConfiguredCodebaseHost({enabled:true,python:'/usr/local/bin/python3',codeRoot:'/repo',registry,pool,chroma,authenticate:async h=>h.authorization??null,authorizePrincipal:auth,
   embedChunk:async text=>{embeds++;return [Math.fround(text.length/100),Math.fround(1/3),Math.fround(.7)]},
   embedQuery:async()=>{queries++;return [.1,1/3,.7]},coordinatorConfig:config});
}
async function call(h,scope,owner,action,body){
 const result=await h.dispatch({method:action==='status'?'GET':'POST',path:'/api/codebase/v1/'+scope.project_id+'/'+scope.source_id+'/'+action,headers:{authorization:owner},body});
 assert.equal(result.status,200,JSON.stringify(result.body));return result.body;
}
const status=(h,sc=s1,p='owner')=>call(h,sc,p,'status');
const query=(h,sc=s1,p='owner')=>call(h,sc,p,'query',{query_text:'find',limit:50});
async function waitChroma(){for(let i=0;i<50;i++){try{if((await fetch('http://chroma:8000/api/v2/heartbeat',{signal:AbortSignal.timeout(1000)})).ok)return}catch{}await new Promise(r=>setTimeout(r,500))}throw Error('Chroma unavailable')}
const asBytes=v=>{const b=Buffer.alloc(v.length*4);v.forEach((x,i)=>b.writeFloatBE(Math.fround(x),i*4));return b.toString('hex')};
async function contents(stage){
 const col=await chroma.getCollection({name:stage.collection_name});
 const raw=await col.get({include:['documents','embeddings','metadatas'],limit:128});
 return raw.ids.map((id,i)=>({id,text:raw.documents[i],vector:asBytes(raw.embeddings[i]),metadata:raw.metadatas[i]})).sort((a,b)=>a.id.localeCompare(b.id));
}
try{
 await waitChroma();
 if(phase==='phase1'){
  await admin.query(CODEBASE_STORAGE_SCHEMA);await admin.query(CODEBASE_QUEUE_SCHEMA);
  await admin.query("CREATE ROLE omfixture_app LOGIN PASSWORD 'omfixture-app-only' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION");
  await admin.query('REVOKE CREATE ON SCHEMA public FROM PUBLIC; GRANT USAGE ON SCHEMA public TO omfixture_app; GRANT SELECT, INSERT, UPDATE ON om_codebase_scope,om_codebase_stage TO omfixture_app; GRANT SELECT,INSERT ON om_codebase_payload,om_codebase_job TO omfixture_app; GRANT UPDATE(status,attempts,next_at) ON om_codebase_job TO omfixture_app; GRANT USAGE,SELECT ON SEQUENCE om_codebase_job_seq_seq TO omfixture_app');
  assert.equal((await pool.query("SELECT has_table_privilege(current_user,'om_codebase_payload','UPDATE') AS update,has_table_privilege(current_user,'om_codebase_payload','DELETE') AS del")).rows[0].update,false);mark('append_only_payload_privilege');
  const first=await init(repo1,'alpha\n');await init(repo2,'other\n');await writeFile(registry,JSON.stringify(registryDoc));
  const h=await host(),co=h.coordinator;
  events.set('first',{...s1,ref_id:'main-v1'});assert.equal(await co.notify('first'),true);assert.equal(await co.notify('first'),false);assert.equal(embeds,0);
  assert.equal((await queue.status(src1))[0].status,'pending');mark('enqueue_before_cpu_and_dedup');
  const initial=await co.tick();assert(initial.every(x=>x.result==='synchronized'));assert.equal(embeds,2);assert.equal((await status(h)).commit,first);
  assert.equal((await query(h,s2,'other')).rows[0].text.trim(),'other');mark('two_scoped_revisions_published');
  await writeFile(join(repo1,'src','a.py'),'middle\n');const mid=commit(repo1);events.set('mid',{...s1,ref_id:'main-v1'});assert.equal(await co.notify('mid'),true);
  await writeFile(join(repo1,'src','a.py'),'current\n');const current=commit(repo1);let n=embeds;await co.tick();assert.equal(embeds,n);
  assert.equal((await queue.status(src1)).find(x=>x.commit===mid).status,'superseded');assert.equal((await status(h)).commit,first);mark('moved_ref_never_indexes_wrong_revision');
  now+=1000;await co.tick();assert.equal((await status(h)).commit,current);assert.equal(embeds-n,1);mark('latest_ref_reconciled');
  await writeFile(join(repo1,'src','a.py'),'pending\n');const pending=commit(repo1);events.set('pending',{...s1,ref_id:'main-v1'});assert.equal(await co.notify('pending'),true);
  const j=(await queue.status(src1)).find(x=>x.commit===pending);assert.equal(j.status,'pending');
  await admin.query("UPDATE om_codebase_job SET status='running',attempts=1 WHERE job_id=$1",[j.id]);mark('persisted_interrupted_claim');
  const stages=(await admin.query("SELECT * FROM om_codebase_stage WHERE status IN ('retired','active') ORDER BY stage_id")).rows;
  assert.equal(stages.length,3);const records=[];
  for(const stage of stages){const payload=(await admin.query("SELECT payload,sha256 FROM om_codebase_payload WHERE stage_id=$1",[stage.stage_id])).rows[0];assert(payload?.payload.length>0);records.push({stage,rows:await contents(stage),payload_sha:payload.sha256});}
  const pointer=(await admin.query('SELECT active_stage_id,active_generation FROM om_codebase_scope ORDER BY project_id')).rows;
  await writeFile(join(root,'expected.json'),JSON.stringify({records,pointer,current,pending,jid:j.id}));mark('all_indexed_revisions_durable');
  const extra={project_id:'extra',source_id:'test',principal:'owner',ref_id:'main-v1'},binding={...b1,project_id:'extra',source_id:'test',namespace:'extra-test'};
  const bounded=createCodebaseRevisionQueue({pool,capacity:1,maxAttempts:2,retryMs:0});
  await bounded.enqueue(extra,binding,'a'.repeat(40));await assert.rejects(bounded.enqueue(extra,binding,'b'.repeat(40)));mark('queue_backpressure');
  const lock=await admin.connect();try{await lock.query('SELECT pg_advisory_lock($1::bigint)',['781204531042178390']);assert.equal((await bounded.drain(extra,()=>{throw Error('unexpected dispatch')})).status,'busy')}finally{await lock.query('SELECT pg_advisory_unlock($1::bigint)',['781204531042178390']);lock.release()}
  mark('same_global_CPU_lock_as_history');
  assert.equal((await bounded.drain(extra,async()=> 'retry')).status,'retry');
  assert.equal((await bounded.drain(extra,async()=> 'retry')).status,'hold');
  assert.equal((await bounded.drain(extra,async()=>{throw Error('unexpected dispatch')})).status,'idle');mark('retry_bounded_HOLD');
 }else{
  const expected=JSON.parse(await readFile(join(root,'expected.json'),'utf8'));
  const storage=createCodebaseStorage({pool,chroma,authorize:async(b,op)=>op==='rebuildRevision'&&['p1','p2'].includes(b.project_id),readBlob:async()=>{throw Error('source must not be read')},embed:async()=>{throw Error('no inference for rebuild')}});
  for(const record of expected.records){
   await assert.rejects(chroma.getCollection({name:record.stage.collection_name}));
   const b=record.stage.project_id==='p1'?b1:b2;
   assert.deepEqual(await storage.rebuildRevision(b,{stage_id:record.stage.stage_id}),record.stage.sealed_receipt);
   assert.deepEqual(await contents(record.stage),record.rows);
   assert.equal((await admin.query('SELECT sha256 FROM om_codebase_payload WHERE stage_id=$1',[record.stage.stage_id])).rows[0].sha256,record.payload_sha);
  }
  assert.deepEqual((await admin.query('SELECT active_stage_id,active_generation FROM om_codebase_scope ORDER BY project_id')).rows,expected.pointer);mark('all_active_retired_rebuilt_bitwise_after_volume_loss');
  const h=await host();assert.equal((await status(h)).commit,expected.current);assert.equal(embeds,0);
  assert.equal((await query(h)).rows[0].text.trim(),'current');assert.equal((await query(h,s2,'other')).rows[0].text.trim(),'other');mark('current_pointer_retrieval_after_rebuild');
  const before=(await queue.status(src1)).find(x=>x.id===expected.jid);assert.equal(before.status,'running');assert.equal(before.attempts,1);
  await h.coordinator.tick();const after=(await queue.status(src1)).find(x=>x.id===expected.jid);assert.equal(after.status,'done');assert.equal(after.attempts,2);assert.equal(embeds,1);
  assert.equal((await status(h)).commit,expected.pending);assert.equal((await query(h)).rows[0].text.trim(),'pending');mark('restart_resumes_same_job_without_replay');
  now+=1000;await h.coordinator.tick();assert.equal(embeds,1);mark('finished_job_idempotent');
  const denied=await h.dispatch({method:'GET',path:'/api/codebase/v1/p2/s1/status',headers:{authorization:'owner'}});assert.equal(denied.status,403);mark('cross_profile_denied');
 }
}finally{await pool.end();await admin.end()}
