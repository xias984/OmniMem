"""Private host adapter. No listener, source writes, raw payload export or cleanup."""
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import uuid

class HistoryDenied(Exception): pass
class HistoryHold(Exception): pass

_IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,199}\Z")
_SHA256 = re.compile(r"[a-f0-9]{64}\Z")
_COMMIT = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")
_KINDS = frozenset(("confirmed","resume","conflict","cancelled","pilot_host_claim_v1",
    "provider_bound","publication_prepared","remote_publication_dispatched","published",
    "publication_cleanup","publication_sealed","archive_cleanup_receipt","publication_non_verifiable","task_verification_failed",
    "recovery_decision_required","provider_result","blocked","task_confirmed","atomic_native_grant_v1","atomic_native_attempt_v1","atomic_native_result_v1","execution_sealed","terminal_cleanup_receipt"))
_MAX_EVENTS = 10000
_MAX_ARTIFACT = 64 * 1024 * 1024
def _id(value):
    return isinstance(value,str) and bool(_IDENT.fullmatch(value)) and ".." not in value

def _path(value):
    return (isinstance(value,str) and len(value)<=512 and not value.startswith("/")
            and not any(x in ("",".","..") for x in value.split("/"))
            and "\\" not in value and not any(ord(c)<32 for c in value)
            and ":" not in value)

@dataclass(frozen=True)
class Scope:
    profile_id:str
    project_id:str
    source_id:str
    repo_id:str
    def __post_init__(self):
        if not all(_id(x) for x in asdict(self).values()): raise ValueError("invalid scope")

@dataclass(frozen=True)
class SourceBinding:
    scope:Scope
    database:Path
    artifacts:Path
    path_prefixes:tuple[str,...]
    def __post_init__(self):
        if not isinstance(self.scope,Scope) or not self.database.is_absolute() or not self.artifacts.is_absolute():
            raise ValueError("trusted absolute path required")
        if not isinstance(self.path_prefixes,tuple) or not self.path_prefixes or not all(
                p.endswith("/") and _path(p[:-1]) for p in self.path_prefixes):
            raise ValueError("invalid path allowlist")

def _allow(authorize,scope,operation):
    if authorize(scope,operation) is not True: raise HistoryDenied("scope denied")
def _run_id(value):
    try:
        if str(uuid.UUID(value)) != value: raise ValueError()
    except (ValueError,TypeError,AttributeError): raise HistoryHold("invalid run ID")

def digest_record(record):
    return hashlib.sha256(json.dumps(record,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()).hexdigest()

def _artifact(conn,root,digest):
    if not isinstance(digest,str) or not _SHA256.fullmatch(digest): raise HistoryHold("invalid evidence digest")
    row=conn.execute("SELECT byte_size FROM artifacts WHERE digest=?",(digest,)).fetchone()
    if row is None or type(row[0]) is not int or not 0<=row[0]<=_MAX_ARTIFACT: raise HistoryHold("evidence metadata unavailable")
    try:
        fd=os.open(root/digest,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,"rb") as f:
            info=os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size!=row[0]: raise HistoryHold("evidence length mismatch")
            hasher=hashlib.sha256(); size=0
            while part:=f.read(65536):
                size+=len(part)
                if size>_MAX_ARTIFACT: raise HistoryHold("evidence too large")
                hasher.update(part)
            if size!=row[0] or hasher.hexdigest()!=digest: raise HistoryHold("evidence integrity mismatch")
    except OSError: raise HistoryHold("evidence unavailable") from None
    return {"sha256":digest,"byte_size":size,"verified":True}

def _event(conn,binding,seq,kind,payload):
    # Unknown event type is retained as a marker, never arbitrary data.
    event={"seq":seq,"kind":kind if kind in _KINDS else "unknown"}
    if kind not in _KINDS: return event
    if not isinstance(payload,dict): raise HistoryHold("invalid event")
    if "task" in payload:
        if not _id(payload["task"]): raise HistoryHold("invalid task identifier")
        event["task"]=payload["task"]
    if kind=="task_confirmed":
        paths=payload.get("verified_paths"); files=payload.get("files")
        if not isinstance(paths,list) or not isinstance(files,dict) or len(paths)>10000: raise HistoryHold("invalid confirmed files")
        selected=[]
        if any(not _path(path) for path in paths) or len(set(paths))!=len(paths): raise HistoryHold("invalid confirmed paths")
        for path in sorted(paths):
            if not any(path.startswith(prefix) for prefix in binding.path_prefixes): continue
            value=files.get(path)
            if not isinstance(value,str): raise HistoryHold("missing verified content")
            selected.append({"path":path,"sha256":hashlib.sha256(value.encode()).hexdigest()})
        event["files"]=selected
    if kind in ("published","publication_prepared","publication_cleanup","publication_sealed","remote_publication_dispatched"):
        sha=payload.get("sha")
        if not isinstance(sha,str) or not _COMMIT.fullmatch(sha): raise HistoryHold("invalid commit")
        event["commit"]=sha
        if kind!="publication_cleanup":
            ref=payload.get("ref")
            if not _id(ref) or not ref.startswith("refs/"): raise HistoryHold("invalid ref")
            event["ref"]=ref
        if kind in ("published","publication_prepared"):
            event["artifact"]=_artifact(conn,binding.artifacts,payload.get("evidence"))
    if kind=="published" and payload.get("protocol")=="nova-atomic-operational-publication-v1":
        if payload.get("commit")!=event["commit"] or not _COMMIT.fullmatch(payload.get("parent","")) or not _COMMIT.fullmatch(payload.get("tree","")):
            raise HistoryHold("atomic publication identity mismatch")
        fs=payload.get("files")
        if not isinstance(fs,dict) or not fs or any(not _path(p) or not isinstance(d,str) or not _SHA256.fullmatch(d) for p,d in fs.items()):
            raise HistoryHold("invalid atomic file manifest")
        for key in ("proof_sha","record_sha"):
            if not isinstance(payload.get(key),str) or not _SHA256.fullmatch(payload[key]):raise HistoryHold("invalid atomic receipt")
            event[key]=payload[key]
        event.update(parent=payload["parent"],tree=payload["tree"],
            files=[{"path":p,"sha256":d} for p,d in sorted(fs.items()) if any(p.startswith(prefix) for prefix in binding.path_prefixes)])
    if kind=="atomic_native_result_v1":
        for key in ("receipt","attempt"):
            if not isinstance(payload.get(key),str) or not _SHA256.fullmatch(payload[key]):raise HistoryHold("invalid native result digest")
            event[key]=payload[key]
        tokens=payload.get("record",{}).get("tokens")
        if not isinstance(tokens,dict) or any(type(tokens.get(k)) is not int or tokens[k]<0 for k in ("input","output")):
            raise HistoryHold("invalid token settlement")
        event["tokens"]={k:tokens[k] for k in ("input","output")}
    if kind=="execution_sealed":
        if payload.get("outcome") not in ("failed","cancelled") or not isinstance(payload.get("base"),str) or not _COMMIT.fullmatch(payload["base"]):
            raise HistoryHold("invalid terminal outcome")
        if not _id(payload.get("lease_id")):raise HistoryHold("invalid terminal lease")
        for key in ("inventory_sha256","proof_sha","record_sha"):
            if not isinstance(payload.get(key),str) or not _SHA256.fullmatch(payload[key]):raise HistoryHold("invalid terminal digest")
            event[key]=payload[key]
        fs=payload.get("files")
        if not isinstance(fs,dict) or not fs or any(not _path(p) or not isinstance(d,str) or not _SHA256.fullmatch(d) for p,d in fs.items()):
            raise HistoryHold("invalid terminal candidate manifest")
        event.update(outcome=payload["outcome"],base=payload["base"],lease_id=payload["lease_id"],
            files=[{"path":p,"sha256":d} for p,d in sorted(fs.items()) if any(p.startswith(prefix) for prefix in binding.path_prefixes)],
            artifact=_artifact(conn,binding.artifacts,payload.get("evidence")))
    if kind=="terminal_cleanup_receipt":
        if payload.get("outcome") not in ("failed","cancelled"):raise HistoryHold("invalid terminal receipt")
        event["outcome"]=payload["outcome"]
        for key in ("archive_sha256","manifest_sha256","receipt_sha256"):
            if not isinstance(payload.get(key),str) or not _SHA256.fullmatch(payload[key]):raise HistoryHold("invalid terminal receipt digest")
            event[key]=payload[key]
    if kind=="publication_sealed":
        if not _id(payload.get("lease_id")) or not isinstance(payload.get("inventory_sha256"),str) or not _SHA256.fullmatch(payload["inventory_sha256"]):
            raise HistoryHold("invalid publication seal")
        event.update(lease_id=payload["lease_id"],inventory_sha256=payload["inventory_sha256"])
    if kind=="archive_cleanup_receipt":
        for key in ("archive_sha256","manifest_sha256","receipt_sha256"):
            if not isinstance(payload.get(key),str) or not _SHA256.fullmatch(payload[key]):raise HistoryHold("invalid cleanup digest")
            event[key]=payload[key]
    if kind=="cancelled":
        event["artifact"]=_artifact(conn,binding.artifacts,payload.get("digest"))
    return event

def read_snapshot(binding,run_id,authorize):
    _allow(authorize,binding.scope,"read"); _run_id(run_id)
    conn=None
    try:
        if not binding.database.is_file() or binding.database.is_symlink(): raise HistoryHold("source unavailable")
        conn=sqlite3.connect(binding.database.as_uri()+"?mode=ro",uri=True,timeout=2)
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        row=conn.execute("SELECT repo_id,operation_id,release_id,status FROM runs WHERE run_id=?",(run_id,)).fetchone()
        if row is None or row[0]!=binding.scope.repo_id: raise HistoryDenied("run outside source scope")
        if not _id(row[1]) or not _id(row[2]) or row[3] not in ("active","suspended","completed","failed","cancelled"):
            raise HistoryHold("unsupported run metadata")
        events=[]
        for seq,kind,raw in conn.execute("SELECT seq,kind,payload FROM run_events WHERE run_id=? ORDER BY seq LIMIT ?",(run_id,_MAX_EVENTS+1)):
            if seq!=len(events)+1 or seq>_MAX_EVENTS or not isinstance(raw,str) or len(raw)>16*1024*1024:
                raise HistoryHold("event sequence or size invalid")
            events.append(_event(conn,binding,seq,kind,json.loads(raw)))
        publications=[e for e in events if e["kind"]=="published"]
        cleanup=[e for e in events if e["kind"]=="publication_cleanup"]
        seals=[e for e in events if e["kind"]=="publication_sealed"]
        receipts=[e for e in events if e["kind"]=="archive_cleanup_receipt"]
        ready=(row[3]=="completed" and len(publications)==1 and len(cleanup)==1
            and publications[0]["commit"]==cleanup[0]["commit"] and cleanup[0]["seq"]>publications[0]["seq"])
        sealed=False
        if seals or receipts:
            if len(seals)!=1 or len(publications)!=1:raise HistoryHold("ambiguous native seal")
            seal=seals[0];pub=publications[0]
            if (seal["seq"]!=pub["seq"]+1 or seal["commit"]!=pub["commit"] or seal["ref"]!=pub["ref"]):
                raise HistoryHold("publication seal mismatch")
            if row[3]=="active":
                if receipts or cleanup or seal["seq"]!=len(events):raise HistoryHold("sealed ledger changed")
                sealed=True
            elif row[3]=="completed":
                if not ready or len(receipts)!=1 or receipts[0]["seq"]!=seal["seq"]+1 or cleanup[0]["seq"]!=seal["seq"]+2 or cleanup[0]["seq"]!=len(events):
                    raise HistoryHold("archived cleanup finalization mismatch")
            else:raise HistoryHold("sealed run is not in valid lifecycle")
        terminal_seals=[e for e in events if e["kind"]=="execution_sealed"]
        terminal_receipts=[e for e in events if e["kind"]=="terminal_cleanup_receipt"]
        if terminal_seals or terminal_receipts:
            if len(terminal_seals)!=1 or publications or cleanup or seals or receipts:
                raise HistoryHold("ambiguous terminal seal")
            ts=terminal_seals[0]
            if row[3]=="active":
                if terminal_receipts or ts["seq"]!=len(events):raise HistoryHold("sealed terminal ledger changed")
            elif row[3] in ("failed","cancelled"):
                if len(terminal_receipts)!=1 or terminal_receipts[0]["outcome"]!=row[3] or ts["outcome"]!=row[3] or terminal_receipts[0]["seq"]!=ts["seq"]+1 or terminal_receipts[0]["seq"]!=len(events):
                    raise HistoryHold("terminal finalization mismatch")
            else:raise HistoryHold("invalid terminal status")
            ready=True
        ready=ready or sealed
        if row[3] in ("completed","failed","cancelled") and not ready: raise HistoryHold("completion not independently evidenced")
        record={"schema":"omnimem-run-history/1","scope":asdict(binding.scope),"run_id":run_id,
                "operation_id":row[1],"release_id":row[2],"status":row[3],"watermark":len(events),
                "events":events,"archive_ready":ready}
        if seals and row[3]=="completed":
            pre={**record,"status":"active","events":events[:seals[0]["seq"]],"watermark":seals[0]["seq"]}
            if digest_record(pre)!=receipts[0]["archive_sha256"]:
                raise HistoryHold("cleanup receipt not bound to pre-cleanup archive")
        if terminal_seals and row[3] in ("failed","cancelled"):
            pre={**record,"status":"active","events":events[:terminal_seals[0]["seq"]],"watermark":terminal_seals[0]["seq"]}
            if digest_record(pre)!=terminal_receipts[0]["archive_sha256"]:raise HistoryHold("terminal cleanup not bound to pre-archive")
        _allow(authorize,binding.scope,"read")
        return {"record":record,"sha256":digest_record(record)}
    except (sqlite3.Error,ValueError,UnicodeError,TypeError): raise HistoryHold("source snapshot unavailable or malformed") from None
    finally:
        if conn is not None: conn.close()

# Migration administrator executes this separately. Runtime is SELECT/INSERT only.
ARCHIVE_SCHEMA = """
CREATE TABLE om_run_history (
 profile_id text NOT NULL, project_id text NOT NULL, source_id text NOT NULL,
 repo_id text NOT NULL, run_id text NOT NULL, digest text NOT NULL,
 watermark bigint NOT NULL CHECK(watermark >= 0),
 status_rank integer NOT NULL CHECK(status_rank BETWEEN 0 AND 2),
 record text NOT NULL,
 PRIMARY KEY(profile_id,project_id,source_id,repo_id,run_id,digest)
);
CREATE INDEX om_run_history_latest ON om_run_history
(profile_id,project_id,source_id,repo_id,run_id,watermark DESC,status_rank DESC);
"""
_WHERE="profile_id=%s AND project_id=%s AND source_id=%s AND repo_id=%s AND run_id=%s"
def _keys(scope,run_id): return (*asdict(scope).values(),run_id)
def _decode(row,scope,run_id):
    if row is None: raise HistoryDenied("record unavailable in scope")
    raw,digest=row
    try: record=json.loads(raw)
    except (ValueError,TypeError): raise HistoryHold("archive corrupt") from None
    if not isinstance(record,dict) or record.get("scope")!=asdict(scope) or record.get("run_id")!=run_id or digest_record(record)!=digest:
        raise HistoryHold("archive integrity mismatch")
    return {"record":record,"sha256":digest}

class PostgresHistoryArchive:
    """Host-instantiated dedicated connection factory. No raw record import."""
    def __init__(self, connect): self.connect=connect
    def _latest_row(self,c,keys):
        return c.execute("SELECT record,digest FROM om_run_history WHERE "+_WHERE+
                         " ORDER BY watermark DESC,status_rank DESC LIMIT 1",keys).fetchone()
    def sync(self,binding,run_id,authorize):
        scope=binding.scope
        _allow(authorize,scope,"archive")
        snapshot=read_snapshot(binding,run_id,authorize)
        record=snapshot["record"]; digest=snapshot["sha256"]; keys=_keys(scope,run_id)
        rank={"active":0,"suspended":1,"completed":2,"failed":2,"cancelled":2}[record["status"]]
        try:
            with self.connect() as c:
                c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(json.dumps(keys),))
                previous=self._latest_row(c,keys)
                if previous:
                    prior=_decode(previous,scope,run_id)
                    if prior["sha256"]==digest:
                        _allow(authorize,scope,"archive")
                        return prior
                    old=prior["record"]
                    if (old["status"] in ("completed","failed","cancelled") or record["watermark"]<old["watermark"]
                        or record["events"][:old["watermark"]]!=old["events"]
                        or record["operation_id"]!=old["operation_id"] or record["release_id"]!=old["release_id"]
                        or (record["watermark"]==old["watermark"] and rank<={"active":0,"suspended":1,"completed":2,"failed":2,"cancelled":2}[old["status"]])):
                        raise HistoryHold("nonmonotonic or conflicting source snapshot")
                _allow(authorize,scope,"archive")
                c.execute("INSERT INTO om_run_history(profile_id,project_id,source_id,repo_id,run_id,digest,watermark,status_rank,record) "+
                          "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                          (*keys,digest,record["watermark"],rank,json.dumps(record,sort_keys=True,separators=(",",":"),ensure_ascii=False)))
                readback=_decode(c.execute("SELECT record,digest FROM om_run_history WHERE "+_WHERE+" AND digest=%s",(*keys,digest)).fetchone(),scope,run_id)
                if readback!=snapshot: raise HistoryHold("archive readback mismatch")
                _allow(authorize,scope,"archive")
            # Verify committed, not just transaction-local, before returning.
            with self.connect() as c:
                committed=_decode(c.execute("SELECT record,digest FROM om_run_history WHERE "+_WHERE+" AND digest=%s",(*keys,digest)).fetchone(),scope,run_id)
            if committed!=snapshot: raise HistoryHold("archive commit not verified")
            _allow(authorize,scope,"archive")
            return committed
        except (HistoryHold,HistoryDenied): raise
        except Exception: raise HistoryHold("archive unavailable or commit uncertain") from None
    def lookup(self,scope,run_id,digest,authorize):
        _allow(authorize,scope,"lookup"); _run_id(run_id)
        if not isinstance(digest,str) or not _SHA256.fullmatch(digest): raise HistoryHold("invalid digest")
        return self._retrieve(scope,run_id,digest,authorize)
    def latest(self,scope,run_id,authorize):
        _allow(authorize,scope,"lookup"); _run_id(run_id)
        return self._retrieve(scope,run_id,None,authorize)
    def _retrieve(self,scope,run_id,digest,authorize):
        keys=_keys(scope,run_id)
        try:
            with self.connect() as c:
                row=(self._latest_row(c,keys) if digest is None else c.execute(
                    "SELECT record,digest FROM om_run_history WHERE "+_WHERE+" AND digest=%s",(*keys,digest)).fetchone())
                result=_decode(row,scope,run_id)
            _allow(authorize,scope,"lookup")
            return result
        except (HistoryHold,HistoryDenied): raise
        except Exception: raise HistoryHold("archive unavailable") from None
