import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp, writeFile, rm, mkdir, rename} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {isAbsolute, join, resolve} from 'node:path';
import {execFileSync} from 'node:child_process';
import {createPrivateCodebaseHost, createGitBridge} from '../src/codebaseHost.js';
// The real bridge is a Linux-only sidecar. Discover a supported interpreter
// from this test environment rather than the original qualification host.
const linuxOnly = {skip: process.platform !== 'linux' ? 'Linux-only Git bridge' : false};
function fixturePython(){
 const explicit=process.env.OM_FIXTURE_PYTHON;
 if(explicit)assert.ok(isAbsolute(explicit),'OM_FIXTURE_PYTHON must be absolute');
 const script='import sys; assert sys.version_info >= (3, 12), "Python 3.12+ required"; print(sys.executable)';
 const python=execFileSync(explicit || 'python3',['-c',script],{encoding:'utf8'}).trim();
 assert.ok(isAbsolute(python),'Python executable must be absolute');
 return python;
}
const root = resolve(import.meta.dirname,'../..');
const binding = {project_id:'p1',source_id:'s1',namespace:'n1',policy_version:'v1',chunk_version:'v1',embedding_version:'v1'};
const scope = {project_id:'p1',source_id:'s1'};
async function fixture(fn) {
 const dir=await mkdtemp(join(tmpdir(),'om-codebase-'));
 try{
 const repo=join(dir,'repo');await mkdir(repo);
 const g=(...args)=>execFileSync('/usr/bin/git',['-C',repo,...args],{stdio:['ignore','pipe','pipe']});
 g('init','-q','-b','main');g('config','user.email','fixture@example.invalid');g('config','user.name','Fixture');
 await mkdir(join(repo,'src'));await writeFile(join(repo,'src','a.py'),'alpha\n');g('add','.');g('commit','-qm','first');
 const registry=join(dir,'registry.json'), doc={schema:'omnimem.source-registry.v1',revision:1,sources:[{binding,repo,trusted_root:dir,ref:'refs/heads/main',prefixes:['src'],extensions:['.py'],max_files:10,max_bytes:10000,read_profiles:['reader','owner'],sync_profiles:['owner']}]};
 await writeFile(registry,JSON.stringify(doc));
 const bridge=await createGitBridge({python:fixturePython(),codeRoot:root,registry});
 await fn({bridge,dir,repo,doc,registry,g});
 }finally{await rm(dir,{recursive:true,force:true})}
}
test('real private CLI binding, manifest and exact pinned bytes',linuxOnly,async()=>fixture(async({bridge,repo})=>{
 assert.deepEqual(await bridge.resolveGrant('reader',scope,'read'),binding);
 assert.equal(await bridge.resolveGrant('reader',scope,'sync'),null);
 const p=await bridge.prepare('owner',scope,null);const f=p.manifest.files[0];
 await writeFile(join(repo,'src','a.py'),'dirty');
 assert.equal(Buffer.from(await bridge.readBlob('owner',scope,p.manifest,f.path,f.blob_sha)).toString(),'alpha\n');
 await assert.rejects(bridge.readBlob('owner',scope,p.manifest,'../bad',f.blob_sha),{code:'INVALID'});
 await rename(repo,repo+'-offline');
 assert.deepEqual(await bridge.resolveGrant('reader',scope,'read'),binding);
 await assert.rejects(bridge.prepare('owner',scope,null),{code:'HOLD'});
}));
test('live registry revocation and changed configuration refuse access',linuxOnly,async()=>fixture(async({bridge,doc,registry})=>{
 assert.deepEqual(await bridge.resolveGrant('reader',scope,'read'),binding);
 doc.sources[0].read_profiles=[];await writeFile(registry,JSON.stringify(doc));
 assert.equal(await bridge.resolveGrant('reader',scope,'read'),null);
 doc.sources[0].read_profiles=['reader'];doc.sources[0].binding.policy_version='v2';
 await writeFile(registry,JSON.stringify(doc));
 assert.equal(await bridge.resolveGrant('reader',scope,'read'),null);
}));
test('private route disabled by default, verified identity and exact body',async()=>{
 const calls=[];const service={status:async(p,s)=>{calls.push([p,s]);return {status:'not_indexed'}},sync:async()=>{throw Error('not expected')},query:async()=>{throw Error('not expected')}};
 const auth=async headers=>headers.authorization==='Bearer fixture-read'?'reader':null;
 const disabled=createPrivateCodebaseHost({service,authenticate:auth});
 const request={method:'GET',path:'/api/codebase/v1/p1/s1/status',headers:{authorization:'Bearer fixture-read'}};
 assert.equal((await disabled.dispatch(request)).status,404);
 const host=createPrivateCodebaseHost({enabled:true,service,authenticate:auth});
 assert.equal((await host.dispatch({...request,headers:{}})).status,403);
 assert.equal((await host.dispatch({...request,path:'/api/codebase/v1/p1/s1/status?profile_id=owner'})).status,404);
 assert.equal((await host.dispatch({...request,body:{profile_id:'owner'}})).status,400);
 assert.equal((await host.dispatch(request)).status,200);
 assert.deepEqual(calls,[['reader',scope]]);
 assert.equal((await host.dispatch({...request,method:'POST',path:'/api/codebase/v1/p1/s1/sync',body:{profile_id:'owner'}})).status,400);
});
