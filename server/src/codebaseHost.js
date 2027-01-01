import {spawn} from 'node:child_process';
import {readFile, stat, realpath} from 'node:fs/promises';
import {isAbsolute} from 'node:path';
import {createHash} from 'node:crypto';
import {createServer} from 'node:http';
import {createCodebaseService} from './codebaseService.js';
import {createCodebaseCoordinator,createSerializedCodebaseService} from './codebaseCoordinator.js';
import {createCodebaseRevisionQueue} from './codebaseRevisionQueue.js';

const MAX_JSON=16*1024*1024, MAX_ERR=64*1024, MAX_BODY=64*1024;
const ID=/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const KEYS=['project_id','source_id','namespace','policy_version','chunk_version','embedding_version'];
const ERRORS=new Set(['INVALID','DENIED','HOLD']);
const exact=(v,k)=>v!==null&&typeof v==='object'&&!Array.isArray(v)&&Object.getPrototypeOf(v)===Object.prototype&&Object.keys(v).sort().join('\0')===[...k].sort().join('\0');
const fail=code=>Object.assign(new Error(code==='DENIED'?'Access denied':code==='INVALID'?'Invalid request':'Service unavailable'),{code});
const safeCode=e=>ERRORS.has(e?.code)?e.code:'HOLD';
const validId=v=>typeof v==='string'&&ID.test(v);
const validScope=v=>exact(v,['project_id','source_id'])&&validId(v.project_id)&&validId(v.source_id);
const bindingOK=(v,s)=>exact(v,KEYS)&&KEYS.every(k=>validId(v[k]))&&v.project_id===s.project_id&&v.source_id===s.source_id;

async function fingerprint(path){
 const info=await stat(path);
 if(!info.isFile()||info.size>MAX_JSON||await realpath(path)!==path)throw fail('HOLD');
 const raw=await readFile(path);if(raw.length>MAX_JSON)throw fail('HOLD');
 return createHash('sha256').update(raw).digest('hex');
}
async function invoke({python,codeRoot,registry,timeoutMs},request){
 const payload=Buffer.from(JSON.stringify(request));
 if(payload.length>MAX_JSON)throw fail('INVALID');
 return new Promise((resolve,reject)=>{
  const child=spawn(python,['-B','-m','tools.omnimem_source_registry',registry],{
   cwd:codeRoot,shell:false,detached:true,stdio:['pipe','pipe','pipe'],
   env:{PATH:'/usr/bin:/bin',LANG:'C.UTF-8',PYTHONNOUSERSITE:'1',PYTHONDONTWRITEBYTECODE:'1'}
  });
  const chunks=[];let out=0,err=0,bad=false,finished=false;
  const kill=()=>{bad=true;if(child.pid){try{process.kill(-child.pid,'SIGKILL')}catch{try{child.kill('SIGKILL')}catch{}}}};
  const timer=setTimeout(kill,timeoutMs);timer.unref();
  const finish=(error,value)=>{if(finished)return;finished=true;clearTimeout(timer);error?reject(error):resolve(value)};
  child.stdout.on('data',b=>{out+=b.length;if(out>MAX_JSON+1){kill();return}if(!bad)chunks.push(b)});
  child.stderr.on('data',b=>{err+=b.length;if(err>MAX_ERR)kill()});
  child.stdin.on('error',()=>kill());
  child.on('error',()=>finish(fail('HOLD')));
  child.on('close',(code,signal)=>{
   if(bad||signal||err!==0)return finish(fail('HOLD'));
   try{
    const reply=JSON.parse(Buffer.concat(chunks).toString('utf8'));
    if(code===0&&!Object.hasOwn(reply,'error'))return finish(null,reply);
    if(code===1&&exact(reply,['error'])&&ERRORS.has(reply.error))return finish(fail(reply.error));
   }catch{}
   finish(fail('HOLD'));
  });
  child.stdin.end(payload);
 });
}

export async function createGitBridge({python,codeRoot,registry,timeoutMs=30000}){
 if(process.platform!=='linux'||![python,codeRoot,registry].every(x=>typeof x==='string'&&isAbsolute(x))||
    !Number.isInteger(timeoutMs)||timeoutMs<100||timeoutMs>120000)throw fail('INVALID');
 const config={python,codeRoot,registry,timeoutMs}, expected=await fingerprint(registry);
 async function call(principal,scope,op,extra){
  if(!validId(principal)||!validScope(scope))throw fail('INVALID');
  // A changed trusted registry, including a revocation, fails closed until an
  // explicit host rebind. Fresh CLI reads enforce grants in every invocation.
  if(await fingerprint(registry)!==expected)throw fail('DENIED');
  const reply=await invoke(config,{op,profile_id:principal,...scope,...extra});
  if(await fingerprint(registry)!==expected)throw fail('DENIED');
  return reply;
 }
 return {
  async resolveGrant(principal,scope,operation){
   if(!['read','sync'].includes(operation))return null;
   try{const b=await call(principal,scope,'resolve',{operation});return bindingOK(b,scope)?b:null}
   catch(e){if(safeCode(e)==='DENIED')return null;throw fail(safeCode(e))}
  },
  prepare:(principal,scope,prior_manifest)=>call(principal,scope,'prepare',{prior_manifest}),
  async readBlob(principal,scope,manifest,path,blob_sha){
   const r=await call(principal,scope,'read_blob',{manifest,path,blob_sha});
   if(!exact(r,['blob_base64'])||typeof r.blob_base64!=='string')throw fail('HOLD');
   const b=Buffer.from(r.blob_base64,'base64');
   if(b.length>1024*1024||b.toString('base64')!==r.blob_base64)throw fail('HOLD');
   return b;
  }
 };
}

export function createPrivateCodebaseHost({enabled=false,service,authenticate}){
 if(typeof authenticate!=='function'||!service)throw fail('INVALID');
 const response=(status,body)=>({status,body});
 const dispatch=async({method,path,headers,body})=>{
  if(enabled!==true)return response(404,{error:'NOT_FOUND'});
  try{
   const match=typeof path==='string'&&/^\/api\/codebase\/v1\/([A-Za-z0-9][A-Za-z0-9._-]{0,127})\/([A-Za-z0-9][A-Za-z0-9._-]{0,127})\/(status|sync|query)$/.exec(path);
   if(!match)return response(404,{error:'NOT_FOUND'});
   const [,project_id,source_id,action]=match;
   if(method!==(action==='status'?'GET':'POST'))return response(405,{error:'INVALID'});
   const principal=await authenticate(headers);
   if(!validId(principal))throw fail('DENIED');
   if(action==='status'&&body!==undefined||action==='sync'&&!exact(body??{},[])||
      action==='query'&&!exact(body,['query_text','limit']))throw fail('INVALID');
   const scope={project_id,source_id};
   const result=await (action==='query'?service.query(principal,scope,body):service[action](principal,scope));
   // Revalidate the authenticated identity before emitting any response.
   if(await authenticate(headers)!==principal)throw fail('DENIED');
   return response(200,result);
  }catch(e){const code=safeCode(e);return response({INVALID:400,DENIED:403,HOLD:503}[code],{error:code})}
 };
 // No listen on import or construction; trusted host owns private Unix socket.
 const server=createServer(async(req,res)=>{
  let n=0;const bufs=[];
  const send=(status,body)=>{if(res.destroyed||res.headersSent)return;res.writeHead(status,{'content-type':'application/json','cache-control':'no-store'});res.end(JSON.stringify(body))};
  try{
   if(enabled!==true){req.resume();return send(404,{error:'NOT_FOUND'})}
   for await(const b of req){n+=b.length;if(n>MAX_BODY){send(413,{error:'INVALID'});return}bufs.push(b)}
   let body;if(n){try{body=JSON.parse(Buffer.concat(bufs).toString('utf8'))}catch{return send(400,{error:'INVALID'})}}
   const result=await dispatch({method:req.method,path:req.url,headers:req.headers,body});send(result.status,result.body);
  }catch{send(503,{error:'HOLD'})}
 });
 server.requestTimeout=35000;server.headersTimeout=10000;
 return {dispatch,server};
}

export async function createConfiguredCodebaseHost({enabled=false,python,codeRoot,registry,pool,chroma,authenticate,authorizePrincipal,embedChunk,embedQuery,coordinatorConfig=null}){
 if(enabled!==true)return createPrivateCodebaseHost({enabled:false,service:{},authenticate});
 if(typeof authorizePrincipal!=='function')throw fail('INVALID');
 const gitBridge=await createGitBridge({python,codeRoot,registry});
 const service=createCodebaseService({pool,chroma,gitBridge,embedChunk,embedQuery,
  resolveGrant:async(principal,scope,operation)=>await authorizePrincipal(principal,scope,operation)===true?gitBridge.resolveGrant(principal,scope,operation):null});
 if(coordinatorConfig===null)return createPrivateCodebaseHost({enabled:true,service,authenticate});
 const serial=createSerializedCodebaseService(service);
 const {durableJobs,...schedule}=coordinatorConfig;
 const jobs=durableJobs?createCodebaseRevisionQueue({...durableJobs,pool}):null;
 const guarded=jobs?{...serial,sync:(...args)=>jobs.withExclusive(()=>serial.sync(...args)),
    query:(...args)=>jobs.withExclusive(()=>serial.query(...args))}:serial;
 // syncExpected is already called within drain's same DB advisory lock.
 const coordinator=createCodebaseCoordinator({...schedule,jobs,service:guarded,gitBridge,authorizePrincipal});
 const host=createPrivateCodebaseHost({enabled:true,service:{...guarded,status:coordinator.status},authenticate});
 return {...host,coordinator};
}
