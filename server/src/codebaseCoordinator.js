const ID=/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const SHA=/^[0-9a-f]{40}$/;
const GEN=/^[0-9a-f]{64}$/;
const exact=(x,keys)=>x!==null&&typeof x==='object'&&!Array.isArray(x)&&Object.getPrototypeOf(x)===Object.prototype&&Object.keys(x).sort().join('\0')===[...keys].sort().join('\0');
const id=x=>typeof x==='string'&&ID.test(x);
const sha=x=>typeof x==='string'&&SHA.test(x);
const key=x=>JSON.stringify([x.project_id,x.source_id]);
const scopeOf=x=>({project_id:x.project_id,source_id:x.source_id});
const scopeOK=x=>exact(x,['project_id','source_id'])&&id(x.project_id)&&id(x.source_id);
const fault=code=>Object.assign(Error(code==='DENIED'?'Access denied':'Service unavailable'),{code});
const nil=()=>({verified_at:null,local_commit:null,indexed_commit:null,generation:null,result:'unknown'});
function checkActive(v){
 if(!v||!['indexed','not_indexed'].includes(v.status)||
    (v.status==='indexed'&&(!sha(v.commit)||typeof v.generation!=='string'||!GEN.test(v.generation)))||
    (v.status==='not_indexed'&&(v.commit!==null||v.generation!==null)))throw fault('HOLD');
 return v;
}

// All ports are host-owned. No timer, shell, listener, fetch or model is started
// by this module. The single scheduler owner calls tick; a verified receipt
// may wake a registered source but cannot select a path or commit.
export function createCodebaseCoordinator({sources,service,gitBridge,authorizePrincipal,verifyReceipt,
 jobs=null,clock=Date.now,intervalMs=60000,baseBackoffMs=60000,maxBackoffMs=900000}={}){
 if(!Array.isArray(sources)||sources.length>128||!service||!gitBridge||
    typeof authorizePrincipal!=='function'||typeof verifyReceipt!=='function'||typeof clock!=='function'||
    ![intervalMs,baseBackoffMs,maxBackoffMs].every(n=>Number.isSafeInteger(n)&&n>=1000&&n<=86400000)||
    maxBackoffMs<baseBackoffMs||(jobs!==null&&(!['enqueue','drain','status'].every(k=>typeof jobs[k]==='function')||typeof service.syncExpected!=='function')))throw fault('HOLD');
 const states=new Map(),seen=new Set();let flight=null;
 for(const x of sources){
  if(!exact(x,['project_id','source_id','principal','ref_id'])||!Object.values(x).every(id)||states.has(key(x)))throw fault('HOLD');
  states.set(key(x),{scope:scopeOf(x),principal:x.principal,ref_id:x.ref_id,due:0,backoffUntil:0,failures:0,pending:false,observation:nil()});
 }
 function now(){const ms=clock();if(!Number.isSafeInteger(ms)||ms<0||ms>8640000000000000)throw fault('HOLD');return ms}
 async function permitted(p,s,op){
  if(await authorizePrincipal(p,{...s},op)!==true)throw fault('DENIED');
  const binding=await gitBridge.resolveGrant(p,{...s},op);
  if(!binding||binding.project_id!==s.project_id||binding.source_id!==s.source_id)throw fault('DENIED');
  return binding;
 }
 async function observe(state){
  const binding=await permitted(state.principal,state.scope,'sync');
  const prepared=await gitBridge.prepare(state.principal,{...state.scope},null);
  if(!prepared?.manifest||prepared.manifest.project_id!==state.scope.project_id||prepared.manifest.source_id!==state.scope.source_id||!sha(prepared.manifest.commit))throw fault('HOLD');
  await permitted(state.principal,state.scope,'sync');
  return {commit:prepared.manifest.commit,binding};
 }
 async function reconcile(state){
  // Read only the actual durable pointer, never assume a previous completion.
  await permitted(state.principal,state.scope,'read');
  let active=checkActive(await service.status(state.principal,{...state.scope}));
  let observed=await observe(state),local=observed.commit,result='unchanged';
  if(jobs!==null){
   const source={...state.scope,principal:state.principal,ref_id:state.ref_id};
   // A full queue must drain its existing jobs before retrying a newer tip.
   try{await jobs.enqueue(source,observed.binding,local)}catch(e){if(e?.code!=='QUEUE_FULL')throw e}
   const outcome=await jobs.drain(source,async(job,recoverOnly)=>{
    const binding=await permitted(state.principal,state.scope,'sync');
    if(JSON.stringify(Object.entries(binding).sort())!==JSON.stringify(Object.entries(job.binding).sort()))throw fault('DENIED');
    const before=checkActive(await service.status(state.principal,{...state.scope}));
    if(before.commit===job.commit)return 'done';
    if(recoverOnly)return 'hold';
    const receipt=await service.syncExpected(state.principal,{...state.scope},job);
    if(receipt?.status==='superseded')return 'superseded';
    if(!receipt||!['committed','noop'].includes(receipt.status)||receipt.commit!==job.commit)throw fault('HOLD');
    const persisted=checkActive(await service.status(state.principal,{...state.scope}));
    if(persisted.commit!==job.commit||persisted.generation!==receipt.generation)throw fault('HOLD');
    result=receipt.status==='committed'?'synchronized':'unchanged';return 'done';
   });
   if(['retry','hold','busy'].includes(outcome?.status))throw fault('HOLD');
   active=checkActive(await service.status(state.principal,{...state.scope}));
   local=(await observe(state)).commit;
  }else
  if(active.commit!==local){
   const receipt=await service.sync(state.principal,{...state.scope});
   if(!receipt||!['committed','noop'].includes(receipt.status)||!sha(receipt.commit))throw fault('HOLD');
   active=checkActive(await service.status(state.principal,{...state.scope}));
   if(active.commit!==receipt.commit||active.generation!==receipt.generation)throw fault('HOLD');
   local=(await observe(state)).commit;
   result=receipt.status==='committed'?'synchronized':'unchanged';
  }
  await permitted(state.principal,state.scope,'read');
  const at=now();
  state.observation={verified_at:new Date(at).toISOString(),local_commit:local,indexed_commit:active.commit,generation:active.generation,result:active.commit===local?result:'stale'};
  state.failures=0;state.backoffUntil=0;state.due=at+intervalMs;
  // A later commit that moved during publication gets a future bounded
  // reconciliation, never an unbounded same-tick loop.
 }
 async function cycle(){
  const report=[];
  for(const state of states.values()){
   const t=now();
   if(t<state.backoffUntil||(!state.pending&&t<state.due))continue;
   state.pending=false;
   try{await reconcile(state)}
   catch(e){
    state.failures=Math.min(state.failures+1,32);
    const wait=Math.min(maxBackoffMs,baseBackoffMs*2**Math.min(state.failures-1,20));
    state.backoffUntil=now()+wait;state.due=state.backoffUntil;
    state.observation={...nil(),result:e?.code==='DENIED'?'denied':'hold'};
   }
   report.push({...state.scope,...state.observation});
  }
  return report;
 }
 function tick(){
  if(!flight)flight=Promise.resolve().then(cycle).finally(()=>{flight=null});
  return flight;
 }
 async function notify(receiptId){
  if(!id(receiptId)||seen.has(receiptId))return false;
  let verified;try{verified=await verifyReceipt(receiptId)}catch{return false}
  // The verifier maps an authenticated terminal receipt to these exact
  // registered IDs. Untrusted event fields are not forwarded to Git.
  if(!exact(verified,['project_id','source_id','ref_id'])||!Object.values(verified).every(id)||seen.has(receiptId))return false;
  const state=states.get(key(verified));if(!state||state.ref_id!==verified.ref_id)return false;
  if(jobs!==null){
   try{
    const observed=await observe(state);
    const saved=await jobs.enqueue({...state.scope,principal:state.principal,ref_id:state.ref_id},observed.binding,observed.commit);
    if(!saved.created)return false;
   }catch{return false}
  }
  seen.add(receiptId);if(seen.size>1024)seen.delete(seen.values().next().value);
  state.pending=true;return true;
 }
 async function status(principal,scope){
  if(!id(principal)||!scopeOK(scope))throw fault('DENIED');
  await permitted(principal,scope,'read');
  const active=checkActive(await service.status(principal,{...scope}));
  const last=states.get(key(scope))?.observation??nil();
  await permitted(principal,scope,'read');
  // A pointer update outside this coordinator invalidates its observation.
  const same=last.verified_at!==null&&last.indexed_commit===active.commit&&last.generation===active.generation;
  const observation=same?{...last}:{...nil(),result:last.result==='hold'||last.result==='denied'?last.result:'unknown'};
  const state=states.get(key(scope));
  const pending=jobs!==null&&state?await jobs.status({...state.scope,principal:state.principal,ref_id:state.ref_id}):null;
  await permitted(principal,scope,'read');
  return {...active,...(pending===null?{}:{indexing_jobs:pending}),freshness:same?(last.local_commit===active.commit?'verified':'stale'):'unknown',observation};
 }
 return {tick,notify,status};
}

// One lane for scheduled sync and manual sync/query through this host.
// Status is read-only and can still be displayed during an embedding.
export function createSerializedCodebaseService(service){
 let busy=false;
 const run=async(action,args)=>{
  if(busy)throw fault('HOLD');
  busy=true;
  try{return await service[action](...args)}finally{busy=false}
 };
 return {status:(...args)=>service.status(...args),sync:(...args)=>run('sync',args),...(typeof service.syncExpected==='function'?{syncExpected:(...args)=>run('syncExpected',args)}:{}),query:(...args)=>run('query',args)};
}
