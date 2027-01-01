import test from 'node:test';
import assert from 'node:assert/strict';
import * as q from '../src/codebaseRevisionQueue.js';
const source={project_id:'p1',source_id:'s1',principal:'owner',ref_id:'main-v1'};
const binding={project_id:'p1',source_id:'s1',namespace:'p1-s1',policy_version:'v1',chunk_version:'v1',embedding_version:'v1'};
test('revision identity pins source, principal, approved ref, binding and commit',()=>{
 const a=q.revisionJob(source,binding,'a'.repeat(40));
 assert.equal(a.id,q.revisionJob(source,binding,'a'.repeat(40)).id);
 for(const [s,b,c] of [[source,binding,'b'.repeat(40)],[{...source,principal:'other'},binding,'a'.repeat(40)],[{...source,ref_id:'new-ref'},binding,'a'.repeat(40)],[source,{...binding,embedding_version:'v2'},'a'.repeat(40)]])assert.notEqual(a.id,q.revisionJob(s,b,c).id);
 assert.throws(()=>q.revisionJob(source,{...binding,project_id:'p2'},'a'.repeat(40)));
});
test('manual codebase embedding uses same global history lock and never waits',async()=>{
 let held=true,calls=0,unlocks=0,releases=0;
 const pool={async connect(){return {async query(sql,args){
   assert.deepEqual(args,['781204531042178390']);
   if(sql.includes('pg_try_advisory_lock')){if(held)return {rows:[{locked:false}]};held=true;return {rows:[{locked:true}]}}
   if(sql.includes('pg_advisory_unlock')){unlocks++;held=false;return {rows:[{unlocked:true}]}}
   throw Error('unexpected SQL')
 },release(){releases++}}}};
 const queue=q.createCodebaseRevisionQueue({pool});
 await assert.rejects(queue.withExclusive(async()=>{calls++}),{code:'HOLD'});
 assert.equal(calls,0);held=false;
 assert.equal(await queue.withExclusive(async()=>{calls++;return 'ok'}),'ok');
 assert.equal(calls,1);assert.equal(unlocks,1);assert.equal(releases,2);
});
