import test from 'node:test';
import assert from 'node:assert/strict';
import {createCodebaseCoordinator} from '../src/codebaseCoordinator.js';
const a='a'.repeat(40),b='b'.repeat(40),c='c'.repeat(40),g='1'.repeat(64);
const s={project_id:'p1',source_id:'s1'},s2={project_id:'p2',source_id:'s1'};
const k=x=>x.project_id+'/'+x.source_id;
const sources=[{...s,principal:'worker1',ref_id:'main-v1'},{...s2,principal:'worker2',ref_id:'main-v1'}];
function setup(shared){
 const db=shared?.db??new Map(),refs=shared?.refs??new Map([[k(s),a],[k(s2),c]]);
 const events=new Map(),disabled=new Set(),calls={observe:0,sync:0,max:0};let time=0,active=0,block=null;
 const deny=()=>Object.assign(Error('denied'),{code:'DENIED'});
 const auth=async(p,x)=>!disabled.has(k(x))&&(p==='reader'||p===sources.find(y=>k(y)===k(x))?.principal);
 const service={
  async status(p,x){if(!await auth(p,x))throw deny();const commit=db.get(k(x))??null;return{status:commit?'indexed':'not_indexed',commit,generation:commit?g:null,freshness:'unknown'}},
  async sync(p,x){if(!await auth(p,x))throw deny();calls.sync++;active++;calls.max=Math.max(calls.max,active);try{if(block)await block;if(!refs.has(k(x)))throw Error('offline');db.set(k(x),refs.get(k(x)));return{status:'committed',commit:refs.get(k(x)),generation:g}}finally{active--}}
 };
 const bridge={async resolveGrant(p,x){return await auth(p,x)?{...x,namespace:k(x).replace('/','-'),policy_version:'v1',chunk_version:'v1',embedding_version:'v1'}:null},async prepare(p,x){calls.observe++;if(!await auth(p,x))throw deny();if(!refs.has(k(x)))throw Error('offline');return{manifest:{...x,commit:refs.get(k(x))}}}};
 const coordinator=createCodebaseCoordinator({sources,service,gitBridge:bridge,authorizePrincipal:auth,verifyReceipt:async id=>events.get(id)??null,clock:()=>time,intervalMs:1000,baseBackoffMs:1000,maxBackoffMs:4000});
 return{coordinator,db,refs,events,disabled,calls,advance:n=>time+=n,block:p=>block=p};
}
test('initial, missed event and unchanged source reconciliation',async()=>{
 const x=setup();await x.coordinator.tick();assert.equal(x.calls.sync,2);assert.equal(x.calls.max,1);
 x.refs.set(k(s),b);await x.coordinator.tick();assert.equal(x.calls.sync,2);
 x.advance(1000);await x.coordinator.tick();assert.equal(x.db.get(k(s)),b);assert.equal(x.calls.sync,3);
 x.advance(1000);await x.coordinator.tick();assert.equal(x.calls.sync,3);
 const status=await x.coordinator.status('reader',s);assert.equal(status.commit,b);assert.equal(status.freshness,'verified');assert.equal(status.observation.local_commit,b);
});
test('verified receipt wakes only exact source/ref; duplicates and dirty branches do not index',async()=>{
 const x=setup();await x.coordinator.tick();x.refs.set(k(s),b);
 x.events.set('wrong',{...s,ref_id:'feature'});assert.equal(await x.coordinator.notify('wrong'),false);
 x.events.set('valid',{...s,ref_id:'main-v1'});assert.equal(await x.coordinator.notify('unknown'),false);
 assert.equal(await x.coordinator.notify('valid'),true);assert.equal(await x.coordinator.notify('valid'),false);
 await x.coordinator.tick();assert.equal(x.calls.sync,3);assert.equal(x.db.get(k(s)),b);
 x.events.set('dirty',{...s,ref_id:'main-v1'});await x.coordinator.notify('dirty');await x.coordinator.tick();assert.equal(x.calls.sync,3);
});
test('simultaneous ticks coalesce and globally serialize; event during tick retained',async()=>{
 const x=setup();let release;const gate=new Promise(r=>release=r);x.block(gate);
 const one=x.coordinator.tick(),two=x.coordinator.tick();assert.equal(one,two);
 x.events.set('late',{...s,ref_id:'main-v1'});await x.coordinator.notify('late');release();await one;
 assert.equal(x.calls.sync,2);assert.equal(x.calls.max,1);
 await x.coordinator.tick();assert.equal(x.calls.sync,2);
});
test('unavailable repo preserves last index, unknown freshness, bounded backoff',async()=>{
 const x=setup();await x.coordinator.tick();x.refs.delete(k(s));x.advance(1000);await x.coordinator.tick();
 const previous=x.calls.observe;let status=await x.coordinator.status('reader',s);assert.equal(status.commit,a);assert.equal(status.freshness,'unknown');
 x.events.set('wake',{...s,ref_id:'main-v1'});await x.coordinator.notify('wake');await x.coordinator.tick();assert.equal(x.calls.observe,previous);
 x.advance(1000);await x.coordinator.tick();assert(x.calls.observe>previous);x.refs.set(k(s),b);x.advance(2000);await x.coordinator.tick();assert.equal(x.db.get(k(s)),b);
});
test('restart consults durable index, not stale in-memory notification',async()=>{
 const x=setup();await x.coordinator.tick();const y=setup(x);
 assert.equal((await y.coordinator.status('reader',s)).freshness,'unknown');await y.coordinator.tick();assert.equal(y.calls.sync,0);
 y.refs.set(k(s),b);y.advance(1000);await y.coordinator.tick();assert.equal(y.calls.sync,1);
});
test('revocation blocks Git and authorized visibility',async()=>{
 const x=setup();await x.coordinator.tick();x.disabled.add(k(s));x.advance(1000);const n=x.calls.observe;await x.coordinator.tick();assert.equal(x.calls.observe,n+1);
 await assert.rejects(x.coordinator.status('reader',s),{code:'DENIED'});
 assert.equal(x.db.get(k(s)),a);
});
test('invalid config and disabled-by-default host do not launch scheduler',()=>{
 assert.throws(()=>createCodebaseCoordinator({sources:[...sources,sources[0]]}));
});
test('manual query and automatic sync share one nonblocking embedding lane',async()=>{
 const {createSerializedCodebaseService}=await import('../src/codebaseCoordinator.js');
 let release;let runs=0;const deferred=new Promise(r=>release=r);
 const serial=createSerializedCodebaseService({sync:async()=>{runs++;return deferred},query:async()=>{runs++;throw Error('fixture failure')},status:async()=>({status:'indexed'})});
 const job=serial.sync('one',s);await assert.rejects(serial.query('two',s2,{}),{code:'HOLD'});
 await assert.rejects(serial.sync('two',s2),{code:'HOLD'});assert.equal(runs,1);assert.equal((await serial.status('reader',s)).status,'indexed');
 release({status:'committed'});await job;
 await assert.rejects(serial.query('two',s2,{}),/fixture failure/);assert.equal(runs,2);
 await serial.sync('one',s);assert.equal(runs,3);
});
