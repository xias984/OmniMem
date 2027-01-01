import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {mkdir,writeFile,rename,unlink,readFile,mkdtemp,rm} from 'node:fs/promises';
import {join} from 'node:path';
import {request} from 'node:http';
import pg from '/driver/node_modules/pg/lib/index.js';
import {ChromaClient} from '/rt/node_modules/chromadb/dist/chromadb.mjs';
import {CODEBASE_STORAGE_SCHEMA} from '../src/codebaseStorage.js';
import {createConfiguredCodebaseHost} from '../src/codebaseHost.js';

const phase=process.argv[2], root='/lab', registry=join(root,'registry.json'), repo1=join(root,'one'), repo2=join(root,'two');
const {Pool}=pg;
const admin=new Pool({host:'pg',database:'omfixture',user:'omfixture_admin',password:'omfixture-admin-only',max:2,connectionTimeoutMillis:3000});
const pool=new Pool({host:'pg',database:'omfixture',user:'omfixture_app',password:'omfixture-app-only',max:4,connectionTimeoutMillis:3000});
const chroma=new ChromaClient({path:'http://chroma:8000'});
const scope={project_id:'p1',source_id:'s1'}, scope2={project_id:'p2',source_id:'s1'}, scope3={project_id:'p1',source_id:'s2'};
let embeds=0,queries=0,allow=true,loseAck=false,corrupt=false,revokeOnQuery=false,failDb=false,io=0;
const mark=name=>console.log('CASE '+name+' PASS');
const git=(repo,...args)=>execFileSync('/usr/bin/git',['-C',repo,...args],{stdio:['ignore','pipe','pipe']}).toString().trim();
const commit=repo=>{git(repo,'add','-A');git(repo,'commit','-qm','next');return git(repo,'rev-parse','HEAD')};
async function init(repo,files){await mkdir(repo);git(repo,'init','-q','-b','main');git(repo,'config','user.name','Fixture');git(repo,'config','user.email','fixture@example.invalid');await mkdir(join(repo,'src'));for(const [n,t] of Object.entries(files))await writeFile(join(repo,'src',n),t);return commit(repo)}
const item=(s,repo,ns,who)=>({binding:{...s,namespace:ns,policy_version:'v1',chunk_version:'v1',embedding_version:'v1'},repo,trusted_root:root,ref:'refs/heads/main',prefixes:['src'],extensions:['.py'],max_files:20,max_bytes:100000,read_profiles:[who,'reader-'+who],sync_profiles:[who]});
const doc={schema:'omnimem.source-registry.v1',revision:1,sources:[item(scope,repo1,'p1-s1','owner'),item(scope2,repo2,'p2-s1','other'),item(scope3,repo2,'p1-s2','owner')]};
const poolPort={async connect(){io++;if(failDb)throw Error('fixture unavailable');const c=await pool.connect();let promotion=false;return{async query(sql,args){if(sql.startsWith('/*pointer*/'))promotion=true;const r=await c.query(sql,args);if(sql==='COMMIT'&&promotion&&loseAck){loseAck=false;throw Error('lost acknowledgement after real commit')}return r},release(e){c.release(e)}}}};
const chromaPort={createCollection:x=>chroma.createCollection(x),deleteCollection:x=>chroma.deleteCollection(x),async getCollection(x){const c=await chroma.getCollection(x);return {count:()=>c.count(),get:o=>c.get(o),upsert:o=>c.upsert(o),query:async o=>{const r=await c.query(o);if(corrupt&&r.metadatas[0].length)r.metadatas[0][0].commit='f'.repeat(40);if(revokeOnQuery)allow=false;return r}}}};
const authenticate=async h=>({ 'Bearer owner-fixture':'owner','Bearer reader-fixture':'reader-owner','Bearer other-fixture':'other'})[h.authorization]??null;
const runDir=await mkdtemp('/tmp/om-sidecar-'),socket=join(runDir,'api.sock');
let host;
async function call(action,s=scope,auth='owner',body=action==='query'?{query_text:'find',limit:50}:action==='sync'?{}:undefined){
 const token={owner:'owner-fixture',reader:'reader-fixture',other:'other-fixture'}[auth];
 const payload=body===undefined?undefined:JSON.stringify(body);
 return new Promise((ok,no)=>{const r=request({socketPath:socket,method:action==='status'?'GET':'POST',path:'/api/codebase/v1/'+s.project_id+'/'+s.source_id+'/'+action,headers:{...(token?{authorization:'Bearer '+token}:{}),...(payload?{'content-type':'application/json','content-length':Buffer.byteLength(payload)}:{})}},response=>{let text='';response.on('data',x=>text+=x);response.on('end',()=>ok({status:response.statusCode,body:JSON.parse(text)}))});r.on('error',no);r.end(payload)});
}
const good=async(...args)=>{const r=await call(...args);assert.equal(r.status,200,JSON.stringify(r.body));return r.body};
const denied=async(...args)=>assert.equal((await call(...args)).status,403);
const held=async(...args)=>assert.equal((await call(...args)).status,503);
function texts(x){return x.rows.map(r=>r.text.trim()).sort()}
async function waitChroma(){for(let i=0;i<30;i++){try{if((await fetch('http://chroma:8000/api/v2/heartbeat',{signal:AbortSignal.timeout(1000)})).ok)return}catch{}await new Promise(r=>setTimeout(r,500))}throw Error('Chroma unavailable')}
const verifiedReceipts=new Map();let now=0,embedHold=null,entered=null;
const config={sources:[{...scope,principal:'owner',ref_id:'main-v1'},{...scope2,principal:'other',ref_id:'main-v1'}], verifyReceipt:async id=>verifiedReceipts.get(id)??null,clock:()=>now,intervalMs:1000,baseBackoffMs:1000,maxBackoffMs:4000};
try{
 await waitChroma();
 if(phase==='phase1'){
  await admin.query(CODEBASE_STORAGE_SCHEMA);
  await admin.query("CREATE ROLE omfixture_app LOGIN PASSWORD 'omfixture-app-only' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION");
  await admin.query('REVOKE CREATE ON SCHEMA public FROM PUBLIC; GRANT USAGE ON SCHEMA public TO omfixture_app; GRANT SELECT, INSERT, UPDATE ON om_codebase_scope,om_codebase_stage TO omfixture_app; GRANT SELECT, INSERT ON om_codebase_payload TO omfixture_app');
  await init(repo1,{'a.py':'alpha\n','b.py':'before\n','c.py':'remove\n'});
  await init(repo2,{'e.py':'other\n'});await writeFile(registry,JSON.stringify(doc));
 }
 host=await createConfiguredCodebaseHost({enabled:true,python:'/usr/local/bin/python3',codeRoot:'/repo',registry,pool:poolPort,chroma:chromaPort,authenticate,authorizePrincipal:async()=>allow,embedChunk:async()=>{embeds++;if(embedHold){entered();await embedHold}return [0.1,1/3,0.2]},embedQuery:async()=>{queries++;return [0.1,1/3,0.2]},coordinatorConfig:config});
 const co=host.coordinator;assert(co);
 await new Promise((ok,no)=>host.server.once('error',no).listen(socket,ok));
 if(phase==='phase1'){
  assert.equal((await good('status')).freshness,'unknown');
  const first=await co.tick();assert.equal(first.length,2);assert(first.every(x=>x.result==='synchronized'));
  assert.equal(embeds,4);assert.deepEqual(texts(await good('query')),['alpha','before','remove']);assert.deepEqual(texts(await good('query',scope2,'other')),['other']);
  const initial=await good('status');assert.equal(initial.freshness,'verified');assert.equal(initial.observation.local_commit,git(repo1,'rev-parse','HEAD'));mark('initial_two_repo_serial');
  // No receipt: polling catches actual committed edits/deletions.
  await writeFile(join(repo1,'src','b.py'),'after\n');await unlink(join(repo1,'src','c.py'));const missed=commit(repo1);
  assert.equal((await co.tick()).length,0);now+=1000;let n=embeds;await co.tick();assert.equal(embeds-n,1);
  assert.equal((await good('status')).commit,missed);assert.deepEqual(texts(await good('query')),['after','alpha']);mark('missed_event_reconcile');
  // Verified receipt with exact registered ref ID wakes immediately, not its payload commit.
  await writeFile(join(repo1,'src','a.py'),'updated\n');const advanced=commit(repo1);
  verifiedReceipts.set('good',{...scope,ref_id:'main-v1'});assert.equal(await co.notify('good'),true);
  assert.equal(await co.notify('good'),false);assert.equal(await co.notify('unknown'),false);
  n=embeds;const run=await co.tick();assert.equal(run.length,1);assert.equal(run[0].local_commit,advanced);assert.equal(embeds-n,1);
  assert.equal((await good('status')).commit,advanced);mark('approved_ref_advances');
  n=embeds;now+=1000;const same=await co.tick();assert(same.every(x=>x.result==='unchanged'));assert.equal(embeds,n);mark('unchanged_duplicate_no_embedding');
  // Dirty checkout + unapproved branch: even an event cannot alter approved ref.
  git(repo1,'checkout','-qb','feature');await writeFile(join(repo1,'src','a.py'),'unapproved branch\n');commit(repo1);await writeFile(join(repo1,'src','a.py'),'dirty\n');
  verifiedReceipts.set('feature',{...scope,ref_id:'feature-id'});assert.equal(await co.notify('feature'),false);
  verifiedReceipts.set('same-ref',{...scope,ref_id:'main-v1'});await co.notify('same-ref');n=embeds;await co.tick();assert.equal(embeds,n);assert.equal((await good('status')).commit,advanced);mark('dirty_nonapproved_branch_ignored');
  // Two wakeups share a single tick; global serialized source execution.
  await writeFile(join(repo1,'src','a.py'),'unapproved branch\n');git(repo1,'checkout','main');
  await writeFile(join(repo1,'src','a.py'),'parallel-one\n');commit(repo1);await writeFile(join(repo2,'src','e.py'),'parallel-two\n');commit(repo2);now+=1000;
  n=embeds;const p=co.tick(),q=co.tick();assert.equal(p,q);const rows=await p;assert.equal(rows.length,2);assert.equal(embeds-n,2);mark('simultaneous_ticks_coalesce');
  // The host serializes manual requests against the automatic lane.
  await writeFile(join(repo1,'src','a.py'),'serial-lane\n');commit(repo1);now+=1000;
  let release;embedHold=new Promise(r=>release=r);const reached=new Promise(r=>entered=r);
  const automatic=co.tick();await reached;n=embeds;await held('query');await held('sync',scope2,'other');assert.equal(embeds,n);
  release();embedHold=null;await automatic;assert.equal((await good('status')).freshness,'verified');mark('manual_and_auto_share_one_embedding_lane');

  const before=await good('status');await rename(repo1,repo1+'-offline');now+=1000;const unavailable=await co.tick();assert.equal(unavailable.find(r=>r.project_id==='p1').result,'hold');
  const offline=await good('status');assert.equal(offline.commit,before.commit);assert.equal(offline.freshness,'unknown');assert.equal(offline.observation.local_commit,null);
  verifiedReceipts.set('outage',{...scope,ref_id:'main-v1'});await co.notify('outage');assert.equal((await co.tick()).length,0);mark('unavailable_repo_backoff_preserves_index');
  await rename(repo1+'-offline',repo1);await writeFile(join(repo1,'src','a.py'),'recovered\n');const resumed=commit(repo1);now+=1000;await co.tick();assert.equal((await good('status')).commit,resumed);mark('recovery_after_backoff');
  allow=false;now+=1000;n=embeds;const deniedTick=await co.tick();assert(deniedTick.every(r=>r.result==='denied'));assert.equal(embeds,n);await denied('status');allow=true;await denied('status',scope2,'owner');mark('revoked_grant_denies_observation');
  const expected={commit:resumed,other:git(repo2,'rev-parse','HEAD'),generation:(await good('status')).generation,texts:texts(await good('query'))};await writeFile(join(root,'expected.json'),JSON.stringify(expected));
 }else if(phase==='phase2'){
  const expected=JSON.parse(await readFile(join(root,'expected.json'),'utf8'));
  assert.equal((await good('status')).freshness,'unknown');const resumed=await co.tick();assert(resumed.every(r=>r.result==='unchanged'));assert.equal(embeds,0);
  const a=await good('status');assert.equal(a.commit,expected.commit);assert.equal(a.generation,expected.generation);assert.equal(a.freshness,'verified');assert.deepEqual(texts(await good('query')),expected.texts);assert.equal((await good('status',scope2,'other')).commit,expected.other);mark('restart_reconciles_durable_index');
 }else throw Error('phase');
}finally{if(host)await new Promise(ok=>host.server.close(ok));await rm(runDir,{recursive:true,force:true});await pool.end();await admin.end()}
