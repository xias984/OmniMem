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
try{
 await waitChroma();
 if(phase==='phase1'){
  await admin.query(CODEBASE_STORAGE_SCHEMA);
  await admin.query("CREATE ROLE omfixture_app LOGIN PASSWORD 'omfixture-app-only' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION");
  await admin.query('REVOKE CREATE ON SCHEMA public FROM PUBLIC; GRANT USAGE ON SCHEMA public TO omfixture_app; GRANT SELECT, INSERT, UPDATE ON om_codebase_scope,om_codebase_stage TO omfixture_app; GRANT SELECT, INSERT ON om_codebase_payload TO omfixture_app');
  assert.equal((await pool.query("SELECT has_schema_privilege(current_user,'public','CREATE') AS c,has_table_privilege(current_user,'om_codebase_stage','DELETE') AS d")).rows[0].c,false);
  assert.equal((await pool.query("SELECT has_table_privilege(current_user,'om_codebase_stage','DELETE') AS d")).rows[0].d,false);
  await init(repo1,{'a.py':'alpha\n','b.py':'before\n','c.py':'delete\n','d.py':'rename\n'});
  await init(repo2,{'e.py':'other\n'});await writeFile(registry,JSON.stringify(doc));
  const legacy=await chroma.createCollection({name:'omnimem',metadata:{'hnsw:space':'cosine'}});await legacy.upsert({ids:['legacy'],documents:['legacy'],embeddings:[[1,0,0]],metadatas:[{fixture:true}]});mark('host_migration_least_privilege');
 }
 host=await createConfiguredCodebaseHost({enabled:true,python:'/usr/local/bin/python3',codeRoot:'/repo',registry,pool:poolPort,chroma:chromaPort,authenticate,authorizePrincipal:async()=>allow,embedChunk:async()=>{embeds++;return [0.1,1/3,0.2]},embedQuery:async()=>{queries++;return [0.1,1/3,0.2]}});
 await new Promise((ok,no)=>host.server.once('error',no).listen(socket,ok));
 if(phase==='phase1'){
  const absent=await good('query');assert.equal(absent.status,'not_indexed');assert.equal(queries,0);
  const a=await good('sync');assert.equal(a.status,'committed');assert.equal(a.commit,git(repo1,'rev-parse','HEAD'));assert.equal(embeds,4);
  const q=await good('query');assert.deepEqual(texts(q),['alpha','before','delete','rename']);
  for(const row of q.rows){assert.equal(row.metadata.commit,a.commit);assert.equal(row.metadata.blob_sha,git(repo1,'rev-parse',a.commit+':'+row.metadata.path))}mark('initial_query_provenance');
  let n=embeds;await writeFile(join(repo1,'src','b.py'),'after\n');await unlink(join(repo1,'src','c.py'));await rename(join(repo1,'src','d.py'),join(repo1,'src','renamed.py'));await writeFile(join(repo1,'src','new.py'),'new\n');commit(repo1);
  const b=await good('sync');assert.equal(embeds-n,3);assert.deepEqual(texts(await good('query')),['after','alpha','new','rename']);mark('incremental_edit_add_delete_rename_reuse');
  n=embeds;assert.equal((await good('sync')).status,'noop');assert.equal(embeds,n);mark('repeated_noop');
  await good('sync',scope2,'other');await good('sync',scope3,'owner');assert.deepEqual(texts(await good('query',scope2,'other')),['other']);assert.deepEqual(texts(await good('query',scope3,'owner')),['other']);
  const before=io;await denied('query',scope2,'owner');await denied('query',scope,'other');await denied('sync',scope,'reader');await denied('query',scope,'anonymous');assert.equal(io,before);assert.equal((await good('status',scope,'reader')).generation,b.generation);mark('cross_profile_source_denial');
  await writeFile(join(repo1,'src','new.py'),'lost ack\n');commit(repo1);loseAck=true;await held('sync');n=embeds;assert.equal((await good('sync')).status,'noop');assert.equal(embeds,n);mark('lost_ack_reconciles_noop');
  revokeOnQuery=true;const revoked=await call('query');assert.ok([403,503].includes(revoked.status));assert.equal(Object.hasOwn(revoked.body,'rows'),false);allow=true;revokeOnQuery=false;mark('revocation_mid_turn');
  assert.equal((await call('query',scope,'owner',{query_text:'x',limit:51})).status,400);assert.equal((await call('sync',scope,'owner',{repo:'/elsewhere'})).status,400);corrupt=true;await held('query');corrupt=false;mark('malformed_query_provenance');
  const current=await good('status');await rename(repo1,repo1+'-offline');assert.equal((await good('status',scope,'reader')).generation,current.generation);await held('sync');await rename(repo1+'-offline',repo1);failDb=true;await held('status');failDb=false;assert.equal((await good('status')).generation,current.generation);mark('missing_source_or_db_hold');
  const previous=git(repo1,'rev-parse','HEAD');git(repo1,'checkout','--orphan','unrelated');git(repo1,'rm','-rf','.');await mkdir(join(repo1,'src'),{recursive:true});await writeFile(join(repo1,'src','x.py'),'different\n');commit(repo1);git(repo1,'branch','-f','main','HEAD');await held('sync');git(repo1,'branch','-f','main',previous);git(repo1,'checkout','main');
  const changed=structuredClone(doc);changed.sources[0].ref='refs/heads/unrelated';await writeFile(registry,JSON.stringify(changed));await denied('status');await writeFile(registry,JSON.stringify(doc));assert.equal((await good('status')).generation,current.generation);mark('nonancestor_and_config_change_hold');
  assert.equal(await (await chroma.getCollection({name:'omnimem'})).count(),1);mark('unchanged_legacy_collection');
  await writeFile(join(root,'expected.json'),JSON.stringify({generation:current.generation,commit:current.commit,texts:texts(await good('query'))}));
 }else if(phase==='phase2'){
  const expected=JSON.parse(await readFile(join(root,'expected.json'),'utf8'));
  const r=await good('status');assert.equal(r.generation,expected.generation);assert.equal(r.commit,expected.commit);
  assert.deepEqual(texts(await good('query')),expected.texts);assert.equal((await good('sync')).status,'noop');assert.equal(embeds,0);assert.equal(await (await chroma.getCollection({name:'omnimem'})).count(),1);mark('restart_both_databases');
 }else throw Error('phase');
}finally{if(host)await new Promise(ok=>host.server.close(ok));await rm(runDir,{recursive:true,force:true});await pool.end();await admin.end()}
