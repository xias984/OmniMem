"""Private host adapter for a terminal RunControl worker, not a Core publication."""
from dataclasses import asdict
import hashlib,json,os,stat
from pathlib import Path
from tools import omnimem_run_history as h, omnimem_history_sync as s

WORKER_SCHEMA="""
CREATE TABLE om_worker_history (
 profile_id text NOT NULL, project_id text NOT NULL, source_id text NOT NULL,
 repo_id text NOT NULL, run_id text NOT NULL, digest text NOT NULL, record text NOT NULL,
 PRIMARY KEY (profile_id,project_id,source_id,repo_id,run_id)
);
"""
WHERE="profile_id=%s AND project_id=%s AND source_id=%s AND repo_id=%s AND run_id=%s"

def need(ok):
    if not ok: raise h.HistoryHold("unverified worker capture")

def project_worker(scope,owner,rid,run):
    h._run_id(rid)
    try:
        g=run["grant"]; cap=run["capture"]; receipt=run["receipt"]
        if g["owner_id"]!=owner or g["repository"]!=scope.repo_id:
            raise h.HistoryDenied("worker source scope denied")
        need(run["run_id"]==rid and run["mode"]=="result-only" and
             run["state"] in ("CHECKPOINTED","COMPLETED") and cap["terminal"] is True)
        h._run_id(g["native_run_id"])
        common={"run_id":rid,"grant_digest":run["grant_digest"],
                "attempt_digest":g["attempt_digest"],"container_id":receipt["container_id"]}
        need(all(cap[k]==v and receipt[k]==v for k,v in common.items()))
        need(all(h._SHA256.fullmatch(x) for x in (common["grant_digest"],common["attempt_digest"],
             common["container_id"],g["plan_digest"],receipt["image_digest"],cap["raw_sha"])))
        need(h._COMMIT.fullmatch(g["base_commit"]) and
             all(h._id(g[k]) for k in ("task_id","provider_profile","model","effort","result_ref")) and
             cap["result_ref"]==g["result_ref"] and type(cap["raw_bytes"]) is int and
             0<cap["raw_bytes"]<=1048576 and type(cap["exit_code"]) is int and -255<=cap["exit_code"]<=255)
        record={"kind":"runcontrol-worker-v1","scope":asdict(scope),"run_id":rid,
                "native_run_id":g["native_run_id"],"task_id":g["task_id"],
                "grant_digest":common["grant_digest"],"attempt_digest":common["attempt_digest"],
                "container_id":common["container_id"],"plan_digest":g["plan_digest"],
                "base_commit":g["base_commit"],"image_digest":receipt["image_digest"],
                "provider_profile":g["provider_profile"],"model":g["model"],"effort":g["effort"],
                "exit_code":cap["exit_code"],"result_ref":cap["result_ref"],"archive_ready":True,
                "project_published":False,"capture":{"sha256":cap["raw_sha"],"byte_size":cap["raw_bytes"]}}
        return {"record":record,"sha256":h.digest_record(record)}
    except (KeyError,TypeError,AttributeError,ValueError) as exc:raise h.HistoryHold("invalid worker source") from exc

def _private(path,directory=False):
    path=Path(path)
    try:
        st=path.stat(follow_symlinks=False)
        need(path.is_absolute() and path.resolve()==path and st.st_uid==os.geteuid() and
             stat.S_IMODE(st.st_mode)==(0o700 if directory else 0o600) and
             (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode) and st.st_nlink==1))
    except OSError as exc:raise h.HistoryHold("private capture unavailable") from exc
    return path

def _read(path,record):
    try:
        fd=os.open(_private(path),os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,"rb") as f:
            st=os.fstat(f.fileno())
            need(stat.S_ISREG(st.st_mode) and st.st_uid==os.geteuid() and
                 stat.S_IMODE(st.st_mode)==0o600 and st.st_nlink==1 and
                 st.st_size==record["capture"]["byte_size"])
            raw=f.read(1048577)
        need(len(raw)==record["capture"]["byte_size"] and
             hashlib.sha256(raw).hexdigest()==record["capture"]["sha256"])
        return raw
    except OSError as exc:raise h.HistoryHold("capture unavailable") from exc

def verify_capture(root,record):
    dest=_private(root,True)/record["capture"]["sha256"]
    _read(dest,record)
    return record["capture"]["sha256"]

def retain_capture(root,path,record):
    root=_private(root,True); path=_private(path)
    need(root!=path.parent and path.parent not in root.parents)
    raw=_read(path,record);dest=root/record["capture"]["sha256"]
    # Existing immutable proof must be identical. No overwrites.
    try:
        fd=os.open(dest,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    except FileExistsError:pass
    else:
        with os.fdopen(fd,"wb") as f:
            f.write(raw);f.flush();os.fsync(f.fileno())
        fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:os.fsync(fd)
        finally:os.close(fd)
    return verify_capture(root,record)

class WorkerArchive:
    """Bound to a trusted native reader by the calling host; no arbitrary import API."""
    def __init__(self,scope,owner,root,connect,index,receipts,authorize,embed,fingerprint):
        self.scope=scope;self.owner=owner;self.root=_private(root,True);self.connect=connect
        self.index=index;self.receipts=receipts;self.authorize=authorize;self.embed=embed;self.fingerprint=fingerprint;self.queue=None
    def _keys(self,rid):return (*asdict(self.scope).values(),rid)
    def lookup(self,rid):
        h._allow(self.authorize,self.scope,"lookup");h._run_id(rid)
        try:
            with self.connect() as c:
                result=h._decode(c.execute("SELECT record,digest FROM om_worker_history WHERE "+WHERE,
                                           self._keys(rid)).fetchone(),self.scope,rid)
            h._allow(self.authorize,self.scope,"lookup")
            need(result["record"]["kind"]=="runcontrol-worker-v1")
            return result
        except (h.HistoryDenied,h.HistoryHold):raise
        except Exception as exc:raise h.HistoryHold("worker archive unavailable") from exc
    def attest(self,rid):
        snap=self.lookup(rid);h._allow(self.authorize,self.scope,"index")
        s.verify_index(s.index_record(snap,self.fingerprint),self.index,self.receipts)
        verify_capture(self.root,snap["record"])
        h._allow(self.authorize,self.scope,"index")
        return snap["sha256"]
    def prepare(self,core,rid,raw_path):
        h._allow(self.authorize,self.scope,"archive");h._allow(self.authorize,self.scope,"index")
        snap=project_worker(self.scope,self.owner,rid,core.result_status(rid))
        retain_capture(self.root,raw_path,snap["record"])
        try:
            with self.connect() as c:
                c.execute("INSERT INTO om_worker_history(profile_id,project_id,source_id,repo_id,run_id,digest,record) "+
                          "VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                          (*self._keys(rid),snap["sha256"],json.dumps(snap["record"],sort_keys=True)))
                h._allow(self.authorize,self.scope,"archive")
            need(self.lookup(rid)==snap)
        except (h.HistoryDenied,h.HistoryHold):raise
        except Exception as exc:raise h.HistoryHold("worker archive commit uncertain") from exc
        need(project_worker(self.scope,self.owner,rid,core.result_status(rid))==snap)
        h._allow(self.authorize,self.scope,"archive")
        return snap
    def enqueue(self,core,rid,raw_path,queue):
        if queue.scope!=self.scope or queue.fingerprint!=self.fingerprint:raise h.HistoryDenied("queue binding mismatch")
        return queue.enqueue(self.prepare(core,rid,raw_path))
    def __call__(self,core,rid,raw_path):
        snap=self.prepare(core,rid,raw_path)
        if self.queue is not None:
            from tools.omnimem_archive_scheduler import require_done
            from nova_core.runtime.archive_pending import record_pending
            require_done(self.queue.enqueue(snap,before_pending=lambda ident:record_pending("worker",ident)),"worker")
        else:
            s.ensure_index(s.index_record(snap,self.fingerprint),self.index,self.receipts,self.embed,
                           lambda:h._allow(self.authorize,self.scope,"index"))
        need(project_worker(self.scope,self.owner,rid,core.result_status(rid))==snap)
        need(self.attest(rid)==snap["sha256"])
        h._allow(self.authorize,self.scope,"archive")
        return snap["sha256"]
