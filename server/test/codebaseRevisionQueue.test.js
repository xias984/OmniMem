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
