import {createHash} from 'node:crypto';

// Same PostgreSQL session lock as Python history IndexQueue. Pass decimal
// string, not a JS number: bigint exceeds Number.MAX_SAFE_INTEGER.
const WORKER='781204531042178390';
const id=/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const sha=/^[0-9a-f]{40}$/;
const scopeKeys=['project_id','source_id','principal','ref_id'];
const bindingKeys=['project_id','source_id','namespace','policy_version','chunk_version','embedding_version'];
const exact=(v,ks)=>v&&Object.getPrototypeOf(v)===Object.prototype&&Object.keys(v).sort().join('\0')===[...ks].sort().join('\0');
const canonical=v=>JSON.stringify(Object.fromEntries(Object.keys(v).sort().map(k=>[k,v[k]])));
const fault=()=>Object.assign(Error('Codebase index queue HOLD'),{code:'HOLD'});
function scopeKey(source){
 if(!exact(source,scopeKeys)||!scopeKeys.every(k=>typeof source[k]==='string'&&id.test(source[k])))throw fault();
 return canonical(source);
}
export function revisionJob(source,binding,commit){
 const scope=scopeKey(source);
 if(!exact(binding,bindingKeys)||!bindingKeys.every(k=>typeof binding[k]==='string'&&id.test(binding[k]))||binding.project_id!==source.project_id||binding.source_id!==source.source_id||typeof commit!=='string'||!sha.test(commit))throw fault();
 const jobId=createHash('sha256').update(JSON.stringify([scope,canonical(binding),commit])).digest('hex');
 return {id:jobId,source:structuredClone(source),binding:structuredClone(binding),commit};
}
export const CODEBASE_QUEUE_SCHEMA=`
CREATE TABLE IF NOT EXISTS om_codebase_job (
 seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE, job_id text PRIMARY KEY,
 scope_key text NOT NULL, binding jsonb NOT NULL, commit_sha text NOT NULL,
 status text NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','running','retry','done','superseded','hold')),
 attempts integer NOT NULL DEFAULT 0 CHECK(attempts>=0),
 next_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS om_codebase_job_due ON om_codebase_job(scope_key,status,seq);
`;
function decode(source,row){
 const job=revisionJob(source,row.binding,row.commit_sha);
 if(row.scope_key!==scopeKey(source)||row.job_id!==job.id)throw fault();
 return job;
}
const rowSql='SELECT job_id,scope_key,binding,commit_sha,status,attempts FROM om_codebase_job';
export function createCodebaseRevisionQueue({pool,capacity=32,maxAttempts=3,retryMs=60000}){
 if(typeof pool?.connect!=='function'||!Number.isInteger(capacity)||capacity<1||capacity>128||!Number.isInteger(maxAttempts)||maxAttempts<1||maxAttempts>5||!Number.isInteger(retryMs)||retryMs<0||retryMs>900000)throw fault();
 async function transaction(fn){
  const c=await pool.connect();let error;
  try{await c.query('BEGIN');const value=await fn(c);await c.query('COMMIT');return value}
  catch(e){error=e;try{await c.query('ROLLBACK')}catch{}throw e}
  finally{c.release(error)}
 }
 async function enqueue(source,binding,commit){
  const job=revisionJob(source,binding,commit),scope=scopeKey(source);
  return transaction(async c=>{
   await c.query("SELECT pg_advisory_xact_lock(hashtextextended($1,0))",['om-codebase-enqueue:'+scope]);
   const prior=(await c.query(rowSql+' WHERE job_id=$1',[job.id])).rows[0];
   if(prior){decode(source,prior);return {id:job.id,created:false,status:prior.status}}
   const n=Number((await c.query("SELECT count(*) FROM om_codebase_job WHERE scope_key=$1 AND status NOT IN ('done','superseded')",[scope])).rows[0].count);
   if(!Number.isSafeInteger(n))throw fault();
   if(n>=capacity)throw Object.assign(Error('Codebase index queue full'),{code:'QUEUE_FULL'});
   await c.query("INSERT INTO om_codebase_job(job_id,scope_key,binding,commit_sha) VALUES($1,$2,$3::jsonb,$4)",[job.id,scope,canonical(binding),commit]);
   return {id:job.id,created:true,status:'pending'};
  });
 }
 async function drain(source,run){
  const scope=scopeKey(source),c=await pool.connect();let locked=false,error;
  try{
   locked=(await c.query('SELECT pg_try_advisory_lock($1::bigint) AS locked',[WORKER])).rows[0].locked;
   if(!locked)return {status:'busy'};
   await c.query('BEGIN');
   const row=(await c.query(rowSql+" WHERE scope_key=$1 AND status IN ('pending','running','retry') AND next_at<=clock_timestamp() ORDER BY seq LIMIT 1 FOR UPDATE",[scope])).rows[0];
   if(!row){await c.query('COMMIT');return {status:'idle'}}
   const job=decode(source,row),recoverOnly=row.attempts>=maxAttempts;
   const attempts=row.attempts+(recoverOnly?0:1);
   const count=await c.query("UPDATE om_codebase_job SET status='running',attempts=$3 WHERE job_id=$1 AND scope_key=$2",[job.id,scope,attempts]);
   if(count.rowCount!==1)throw fault();
   await c.query('COMMIT');
   let status;
   try{status=await run(job,recoverOnly)}catch(e){status=e?.code==='DENIED'?'hold':'retry'}
   if(!['done','superseded','hold','retry'].includes(status))status='hold';
   if((recoverOnly||attempts>=maxAttempts)&&status==='retry')status='hold';
   const result=await c.query("UPDATE om_codebase_job SET status=$3,next_at=clock_timestamp()+($4::integer * interval '1 millisecond') WHERE job_id=$1 AND scope_key=$2 AND status='running'",[job.id,scope,status,status==='retry'?retryMs:0]);
   if(result.rowCount!==1)throw fault();
   return {id:job.id,status,attempts};
  }catch(e){error=e;try{await c.query('ROLLBACK')}catch{}throw e}
  finally{
   if(locked)try{
    if(!(await c.query('SELECT pg_advisory_unlock($1::bigint) AS unlocked',[WORKER])).rows[0].unlocked)error??=fault();
   }catch(e){error??=e}
   c.release(error);
  }
 }
 async function withExclusive(fn){
  if(typeof fn!=='function')throw fault();
  const c=await pool.connect();let locked=false,error;
  try{
   locked=(await c.query('SELECT pg_try_advisory_lock($1::bigint) AS locked',[WORKER])).rows[0].locked;
   if(!locked)throw fault();
   return await fn();
  }catch(e){error=e;throw e}
  finally{
   if(locked)try{
    if(!(await c.query('SELECT pg_advisory_unlock($1::bigint) AS unlocked',[WORKER])).rows[0].unlocked)error??=fault();
   }catch(e){error??=e}
   c.release(error);
  }
 }
 async function status(source){
  return transaction(async c=>{
   const result=await c.query(rowSql+" WHERE scope_key=$1 ORDER BY seq DESC LIMIT 20",[scopeKey(source)]);
   return result.rows.map(row=>({id:decode(source,row).id,commit:row.commit_sha,status:row.status,attempts:row.attempts}));
  });
 }
 return {enqueue,drain,status,withExclusive};
}
