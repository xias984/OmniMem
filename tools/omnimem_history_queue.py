"""Durable, host-owned index outbox. No listener, timer or auto-dispatch on import."""
from dataclasses import asdict,dataclass
import json
from tools import omnimem_run_history as h, omnimem_history_sync as s

QUEUE_SCHEMA="""
CREATE TABLE IF NOT EXISTS om_history_index_job (
 seq bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
 index_id text PRIMARY KEY, scope text NOT NULL, run_id text NOT NULL,
 archive_sha256 text NOT NULL, fingerprint text NOT NULL,
 status text NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','running','retry','done','hold')),
 attempts integer NOT NULL DEFAULT 0 CHECK(attempts>=0)
);
CREATE INDEX IF NOT EXISTS om_history_index_job_due ON om_history_index_job(scope,status,seq);
"""
# One CPU worker across all provisioned scopes in this database. Separate
# enqueue lock permits short durable enqueue even during a long embedding.
_WORKER=781204531042178390
def _scope(scope):
    if not isinstance(scope,h.Scope):raise h.HistoryDenied("invalid scope")
    return json.dumps(asdict(scope),sort_keys=True,separators=(",",":"))

@dataclass(frozen=True)
class Job:
    index_id:str
    scope:h.Scope
    run_id:str
    archive_sha256:str
    fingerprint:str

def job_for(snapshot,fingerprint,scope):
    if snapshot.get("record",{}).get("scope")!=asdict(scope):raise h.HistoryDenied("archive scope mismatch")
    spec=s.index_record(snapshot,fingerprint)
    run=snapshot["record"]["run_id"];h._run_id(run)
    return Job(spec["id"],scope,run,snapshot["sha256"],fingerprint)

def _load(job,lookup,authorize):
    h._allow(authorize,job.scope,"index")
    snap=lookup(job.scope,job.run_id,job.archive_sha256)
    if job_for(snap,job.fingerprint,job.scope)!=job:raise h.HistoryHold("queued archive mismatch")
    h._allow(authorize,job.scope,"index")
    return s.index_record(snap,job.fingerprint)

def perform(job,lookup,index,receipts,embed,authorize):
    spec=_load(job,lookup,authorize)
    return s.ensure_index(spec,index,receipts,embed,lambda:h._allow(authorize,job.scope,"index"))

class IndexQueue:
    """One trusted scope; durable claims, bounded pending/hold and retries.
    Resolver must read the authoritative archive, never a caller's workspace.
    The host must provide a fresh dedicated connection per invocation.
    """
    def __init__(self,connect,scope,fingerprint,lookup,index,receipts,embed,authorize,capacity=32,max_attempts=3):
        self.scope_key=_scope(scope)
        if not h._id(fingerprint) or not all(callable(x) for x in (connect,lookup,embed,authorize)) or type(capacity) is not int or not 1<=capacity<=128 or type(max_attempts) is not int or not 1<=max_attempts<=5:
            raise ValueError("invalid bounded queue")
        self.connect=connect;self.scope=scope;self.fingerprint=fingerprint
        self.lookup=lookup;self.index=index;self.receipts=receipts;self.embed=embed;self.authorize=authorize
        self.capacity=capacity;self.max_attempts=max_attempts
    def _row(self,conn,index_id):
        return conn.execute("SELECT index_id,scope,run_id,archive_sha256,fingerprint,status,attempts FROM om_history_index_job WHERE index_id=%s",(index_id,)).fetchone()
    def _job(self,row):
        if row[1]!=self.scope_key:raise h.HistoryDenied("queue scope mismatch")
        if row[4]!=self.fingerprint:raise h.HistoryHold("queue embedding mismatch")
        return Job(row[0],self.scope,row[2],row[3],row[4])
    def enqueue(self,snapshot,*,before_pending=None):
        job=job_for(snapshot,self.fingerprint,self.scope)
        _load(job,self.lookup,self.authorize)
        with self.connect() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",("om-queue-enqueue:"+self.scope_key,))
            prior=self._row(c,job.index_id)
            if prior is None:
                count=c.execute("SELECT count(*) FROM om_history_index_job WHERE scope=%s AND status<>'done'",(self.scope_key,)).fetchone()[0]
                if count>=self.capacity:raise h.HistoryHold("index queue full")
                h._allow(self.authorize,self.scope,"index")
                if before_pending is not None:before_pending(job.index_id)
                c.execute("INSERT INTO om_history_index_job(index_id,scope,run_id,archive_sha256,fingerprint) VALUES(%s,%s,%s,%s,%s)",
                          (job.index_id,self.scope_key,job.run_id,job.archive_sha256,job.fingerprint))
            else:
                if self._job(prior)!=job:raise h.HistoryHold("queue identity conflict")
                if prior[5]!="done" and before_pending is not None:
                    h._allow(self.authorize,self.scope,"index");before_pending(job.index_id)
        return self.status(job.index_id)
    def status_or_missing(self,ident):
        h._allow(self.authorize,self.scope,"index")
        if not isinstance(ident,str) or not h._SHA256.fullmatch(ident):raise h.HistoryDenied("invalid index id")
        with self.connect() as c:row=self._row(c,ident)
        if row is not None:self._job(row)
        h._allow(self.authorize,self.scope,"index")
        if row is None:return None
        return {"index_id":ident,"status":row[5],"attempts":row[6]}
    def status(self,ident):
        value=self.status_or_missing(ident)
        if value is None:raise h.HistoryDenied("queue record unavailable")
        return value
    def _state(self,c,job,status):
        cur=c.execute("UPDATE om_history_index_job SET status=%s WHERE index_id=%s AND scope=%s AND status='running'",
                      (status,job.index_id,self.scope_key))
        if cur.rowcount!=1:raise h.HistoryHold("queue transition conflict")
        c.commit()
    def drain_once(self):
        h._allow(self.authorize,self.scope,"index")
        with self.connect() as c:
            # Session lock survives the claim transaction and is released on
            # close/crash; explicit unlock also protects pooled connections.
            if not c.execute("SELECT pg_try_advisory_lock(%s)",(_WORKER,)).fetchone()[0]:
                return {"status":"busy"}
            try:
                row=c.execute("SELECT index_id,scope,run_id,archive_sha256,fingerprint,status,attempts FROM om_history_index_job WHERE scope=%s AND fingerprint=%s AND status IN ('pending','running','retry') ORDER BY seq LIMIT 1 FOR UPDATE",(self.scope_key,self.fingerprint)).fetchone()
                if row is None:return {"status":"idle"}
                job=self._job(row);attempts=row[6]
                if attempts>=self.max_attempts:
                    # Final interrupted claim: attest only, never re-embed.
                    try:
                        s.verify_index(_load(job,self.lookup,self.authorize),self.index,self.receipts)
                        status="done"
                    except (h.HistoryDenied,h.HistoryHold):status="hold"
                    if row[5]!="running":raise h.HistoryHold("unexpected retry state")
                    self._state(c,job,status)
                    return {"index_id":job.index_id,"status":status,"attempts":attempts}
                h._allow(self.authorize,self.scope,"index")
                cur=c.execute("UPDATE om_history_index_job SET status='running',attempts=attempts+1 WHERE index_id=%s AND scope=%s",
                              (job.index_id,self.scope_key))
                if cur.rowcount!=1:raise h.HistoryHold("queue claim conflict")
                c.commit();attempts+=1
                try:
                    perform(job,self.lookup,self.index,self.receipts,self.embed,self.authorize)
                    h._allow(self.authorize,self.scope,"index")
                    status="done"
                except h.HistoryDenied:status="hold"
                except h.HistoryHold:status="hold" if attempts>=self.max_attempts else "retry"
                self._state(c,job,status)
                return {"index_id":job.index_id,"status":status,"attempts":attempts}
            finally:
                c.rollback()
                c.execute("SELECT pg_advisory_unlock(%s)",(_WORKER,))
                c.commit()
    def rebuild(self,ident):
        """Explicit repair for a known completed job; no inference permitted."""
        h._allow(self.authorize,self.scope,"index")
        with self.connect() as c:
            if not c.execute("SELECT pg_try_advisory_lock(%s)",(_WORKER,)).fetchone()[0]:raise h.HistoryHold("index worker busy")
            try:
                row=self._row(c,ident)
                if not row or row[5]!="done":raise h.HistoryHold("no completed job")
                job=self._job(row)
                def no_embed(_):raise h.HistoryHold("rebuild requires retained vector")
                spec=_load(job,self.lookup,self.authorize)
                if self.receipts.load_vector(ident) is None:raise h.HistoryHold("rebuild requires retained vector")
                perform(job,self.lookup,self.index,self.receipts,no_embed,self.authorize)
                return {"index_id":ident,"status":"done","attempts":row[6]}
            finally:
                c.rollback();c.execute("SELECT pg_advisory_unlock(%s)",(_WORKER,));c.commit()
