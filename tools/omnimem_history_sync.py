"""Private host coordinator for projected history. No automatic deletion or listener."""
from dataclasses import asdict, dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import struct
import threading
import urllib.request
import urllib.error
import urllib.parse
import uuid
from tools import omnimem_run_history as h

def scan_runs(binding,after,limit,authorize):
    h._allow(authorize,binding.scope,"read")
    if type(limit) is not int or not 1<=limit<=128: raise ValueError("bounded scan required")
    if after is not None: h._run_id(after)
    if not binding.database.is_file() or binding.database.is_symlink(): raise h.HistoryHold("source unavailable")
    try:
        conn=sqlite3.connect(binding.database.as_uri()+"?mode=ro",uri=True,timeout=2)
        try:
            conn.execute("PRAGMA query_only=ON")
            rows=conn.execute("SELECT run_id FROM runs WHERE repo_id=? AND run_id>? ORDER BY run_id LIMIT ?",
                              (binding.scope.repo_id,after or "",limit)).fetchall()
        finally: conn.close()
    except sqlite3.Error: raise h.HistoryHold("scan unavailable") from None
    ids=[row[0] for row in rows]
    for run in ids:h._run_id(run)
    h._allow(authorize,binding.scope,"read")
    return ids

def verify_retained(record,root):
    if not record.get("archive_ready"):raise h.HistoryHold("source not terminal")
    if not isinstance(root,Path) or not root.is_absolute() or not root.is_dir():
        raise h.HistoryHold("durable evidence root unavailable")
    hashes={}
    for event in record["events"]:
        artifact=event.get("artifact")
        if not artifact: continue
        digest=artifact.get("sha256"); size=artifact.get("byte_size")
        if not isinstance(digest,str) or not h._SHA256.fullmatch(digest) or type(size) is not int or not 0<=size<=h._MAX_ARTIFACT or artifact.get("verified") is not True:
            raise h.HistoryHold("invalid evidence metadata")
        try:
            fd=os.open(root/digest,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
            with os.fdopen(fd,"rb") as f:
                info=os.fstat(f.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size!=size:raise h.HistoryHold("durable evidence size mismatch")
                hasher=hashlib.sha256(); n=0
                while part:=f.read(65536):
                    n+=len(part)
                    if n>h._MAX_ARTIFACT:raise h.HistoryHold("evidence too large")
                    hasher.update(part)
                if n!=size or hasher.hexdigest()!=digest:raise h.HistoryHold("durable evidence digest mismatch")
        except OSError:raise h.HistoryHold("durable evidence unavailable") from None
        hashes[digest]=size
    if not hashes:raise h.HistoryHold("no verified evidence")
    return sorted(hashes)

def index_record(snapshot,fingerprint):
    if not h._id(fingerprint) or snapshot["sha256"]!=h.digest_record(snapshot["record"]):raise h.HistoryHold("invalid index provenance")
    record=snapshot["record"]; scope=record["scope"]; digest=snapshot["sha256"]
    collection="om-history-"+h.digest_record({"scope":scope,"embedding":fingerprint})[:40]
    identity=h.digest_record({"scope":scope,"run":record["run_id"],"archive":digest,"embedding":fingerprint})
    doc=json.dumps({"archive_sha256":digest,"history":record},ensure_ascii=False,sort_keys=True,separators=(",",":"))
    if len(doc.encode())>256*1024:raise h.HistoryHold("history document too large")
    metadata={"profile_id":scope["profile_id"],"project_id":scope["project_id"],"source_id":scope["source_id"],
              "repo_id":scope["repo_id"],"run_id":record["run_id"],"archive_sha256":digest,"embedding":fingerprint}
    return {"collection":collection,"id":identity,"document":doc,"metadata":metadata}

def _vector(values):
    if not isinstance(values,(list,tuple)) or not 1<=len(values)<=4096:raise h.HistoryHold("invalid vector")
    if any(type(x) not in (int,float) or not math.isfinite(x) for x in values):raise h.HistoryHold("invalid vector")
    try: result=[struct.unpack("!f",struct.pack("!f",x))[0] for x in values]
    except (OverflowError,struct.error):raise h.HistoryHold("invalid vector") from None
    if not all(math.isfinite(x) for x in result) or not any(x!=0 for x in result):raise h.HistoryHold("invalid vector")
    return result

def vector_payload(values):
    """Canonical network-order float32, independent of host architecture."""
    v=_vector(values)
    raw=struct.pack("!"+"f"*len(v),*v)
    return raw,hashlib.sha256(raw).hexdigest()

def decode_vector(raw,sha):
    if not isinstance(raw,(bytes,memoryview)) or not 4<=len(raw)<=16384 or len(raw)%4:
        raise h.HistoryHold("invalid vector payload")
    raw=bytes(raw)
    if hashlib.sha256(raw).hexdigest()!=sha:raise h.HistoryHold("vector payload digest mismatch")
    v=_vector(struct.unpack("!"+"f"*(len(raw)//4),raw))
    if vector_payload(v)!=(raw,sha):raise h.HistoryHold("noncanonical vector payload")
    return v

def index_receipt(spec,vector):
    return {"index_id":spec["id"],"archive_sha256":spec["metadata"]["archive_sha256"],
            "embedding":spec["metadata"]["embedding"],"vector_sha256":h.digest_record(vector)}

def verify_index(spec,index,receipts):
    """Read-only attestation; missing or inconsistent bytes always HOLD."""
    vector=receipts.load_vector(spec["id"]);actual=index.read(spec)
    if vector is None or actual is None or vector_payload(vector)!=vector_payload(actual) or receipts.get(spec["id"])!=index_receipt(spec,vector):
        raise h.HistoryHold("unverified index")
    return vector

def ensure_index(spec,index,receipts,embed,allow):
    """Durably capture canonical bytes before publishing Chroma.
    Legacy hashes may be migrated only from an exact, preexisting index.
    A completed receipt is immutable; absent Chroma can be rebuilt from bytes.
    """
    allow()
    ident=spec["id"];receipt=receipts.get(ident);saved=receipts.load_vector(ident);actual=index.read(spec)
    if saved is None:
        if receipt is not None:
            if actual is None or receipt!=index_receipt(spec,actual):
                raise h.HistoryHold("legacy receipt lacks verified vector")
            candidate=actual
        else:
            if actual is not None:raise h.HistoryHold("unattested legacy index")
            candidate=_vector(embed(spec["document"]))
        allow()
        saved=receipts.save_vector(ident,candidate)
    if receipt is not None and receipt!=index_receipt(spec,saved):
        raise h.HistoryHold("receipt and canonical vector mismatch")
    if actual is not None and vector_payload(actual)!=vector_payload(saved):
        raise h.HistoryHold("index and canonical vector mismatch")
    if actual is None:
        allow()
        index.put(spec,saved)
    actual=index.read(spec)
    if actual is None or vector_payload(actual)!=vector_payload(saved):
        raise h.HistoryHold("index readback mismatch")
    allow()
    receipts.save(ident,index_receipt(spec,saved))
    return verify_index(spec,index,receipts)

class ChromaHistory:
    """Explicit host-configured private Chroma v2 endpoint, no default embeddings."""
    def __init__(self,base,tenant="default_tenant",database="default_database"):
        parsed=urllib.parse.urlsplit(base)
        if parsed.scheme not in ("http","https") or not parsed.hostname or parsed.username or parsed.password or parsed.path not in ("","/") or parsed.query or parsed.fragment:
            raise ValueError("invalid private endpoint")
        if any(not h._id(x) or "/" in x for x in (tenant,database)):raise ValueError("invalid Chroma binding")
        self.base=base.rstrip("/")+"/api/v2/tenants/"+urllib.parse.quote(tenant,safe="")+"/databases/"+urllib.parse.quote(database,safe="")+"/collections"
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self,*args,**kwargs):return None
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    def _post(self,path,body):
        req=urllib.request.Request(self.base+path,data=json.dumps(body,allow_nan=False).encode(),headers={"Content-Type":"application/json"},method="POST")
        try:
            with self.opener.open(req,timeout=8) as response:
                raw=response.read(4*1024*1024+1)
                if len(raw)>4*1024*1024:raise h.HistoryHold("index response too large")
                return json.loads(raw)
        except (OSError,ValueError):raise h.HistoryHold("index unavailable") from None
    def _validate_collection(self,name,res):
        if not isinstance(res,dict) or res.get("name")!=name:raise h.HistoryHold("invalid collection binding")
        cid=res.get("id")
        try:cid=str(uuid.UUID(cid))
        except (ValueError,TypeError,AttributeError):raise h.HistoryHold("invalid collection ID") from None
        return "/"+cid
    def _name(self,name):
        if not isinstance(name,str) or not name.startswith("om-history-") or len(name)!=51 or not all(c in "0123456789abcdef" for c in name[11:]):raise h.HistoryHold("invalid collection")
    def _collection(self,name):
        self._name(name)
        return self._validate_collection(name,self._post("",{"name":name,"get_or_create":True}))
    def _lookup_collection(self,name):
        self._name(name)
        try:
            with self.opener.open(self.base+"/"+name,timeout=8) as response:
                raw=response.read(4*1024*1024+1)
                if len(raw)>4*1024*1024:raise h.HistoryHold("index response too large")
                return self._validate_collection(name,json.loads(raw))
        except urllib.error.HTTPError as error:
            if error.code==404:return None
            raise h.HistoryHold("index unavailable") from None
        except (OSError,ValueError):raise h.HistoryHold("index unavailable") from None
    def read(self,spec):
        path=self._lookup_collection(spec["collection"])
        if path is None:return None
        res=self._post(path+"/get",{"ids":[spec["id"]],"include":["documents","metadatas","embeddings"]})
        if not isinstance(res,dict):raise h.HistoryHold("malformed index response")
        if res.get("ids")==[]:return None
        if res.get("ids")!=[spec["id"]] or res.get("documents")!=[spec["document"]] or res.get("metadatas")!=[spec["metadata"]]:
            raise h.HistoryHold("index provenance mismatch")
        vectors=res.get("embeddings")
        if not isinstance(vectors,list) or len(vectors)!=1:raise h.HistoryHold("index vector unavailable")
        return _vector(vectors[0])
    def put(self,spec,vector):
        self._post(self._collection(spec["collection"])+"/upsert",{"ids":[spec["id"]],"documents":[spec["document"]],
                  "metadatas":[spec["metadata"]],"embeddings":[vector]})
        if self.read(spec)!=vector:raise h.HistoryHold("index readback mismatch")
    def query(self,spec,vector,limit=5):
        if type(limit) is not int or not 1<=limit<=20:raise ValueError("bounded results required")
        path=self._lookup_collection(spec["collection"])
        if path is None:raise h.HistoryHold("index collection unavailable")
        res=self._post(path+"/query",{"query_embeddings":[_vector(vector)],"n_results":limit,
                      "include":["documents","metadatas","distances"]})
        try:
            cols=[res[x][0] for x in ("ids","documents","metadatas","distances")]
            if len({len(x) for x in cols})!=1 or len(cols[0])>limit:raise ValueError()
            return list(zip(*cols))
        except (KeyError,IndexError,TypeError,ValueError):raise h.HistoryHold("query malformed") from None

INDEX_VECTOR_MIGRATION="""
CREATE TABLE IF NOT EXISTS om_run_history_vector (
 index_id text PRIMARY KEY, payload bytea NOT NULL, sha256 text NOT NULL,
 CHECK (octet_length(payload) BETWEEN 4 AND 16384 AND octet_length(payload)%4=0)
);
"""
INDEX_SCHEMA="""
CREATE TABLE om_run_history_index (
 index_id text PRIMARY KEY, receipt text NOT NULL
);
"""+INDEX_VECTOR_MIGRATION
class IndexReceipts:
    def __init__(self,connect):self.connect=connect
    def get(self,index_id):
        try:
            with self.connect() as c:
                row=c.execute("SELECT receipt FROM om_run_history_index WHERE index_id=%s",(index_id,)).fetchone()
            return json.loads(row[0]) if row else None
        except Exception:raise h.HistoryHold("index receipt unavailable") from None
    def save(self,index_id,receipt):
        try:
            with self.connect() as c:
                c.execute("INSERT INTO om_run_history_index(index_id,receipt) VALUES(%s,%s) ON CONFLICT DO NOTHING",(index_id,json.dumps(receipt,sort_keys=True)))
            if self.get(index_id)!=receipt:raise h.HistoryHold("index receipt conflict")
        except h.HistoryHold:raise
        except Exception:raise h.HistoryHold("index receipt unverified") from None

    def load_vector(self,index_id):
        if not h._SHA256.fullmatch(index_id):raise h.HistoryHold("invalid index id")
        try:
            with self.connect() as c:
                row=c.execute("SELECT payload,sha256 FROM om_run_history_vector WHERE index_id=%s",(index_id,)).fetchone()
            return decode_vector(row[0],row[1]) if row else None
        except h.HistoryHold:raise
        except Exception:raise h.HistoryHold("canonical vector unavailable") from None
    def save_vector(self,index_id,vector):
        if not h._SHA256.fullmatch(index_id):raise h.HistoryHold("invalid index id")
        raw,sha=vector_payload(vector)
        try:
            with self.connect() as c:
                c.execute("INSERT INTO om_run_history_vector(index_id,payload,sha256) VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",(index_id,raw,sha))
            result=self.load_vector(index_id)
            if result is None or vector_payload(result)!=(raw,sha):raise h.HistoryHold("canonical vector conflict")
            return result
        except h.HistoryHold:raise
        except Exception:raise h.HistoryHold("canonical vector commit uncertain") from None

@dataclass(frozen=True)
class HistorySource:
    binding:h.SourceBinding
    retained_root:Path
    def __post_init__(self):
        root=self.retained_root.resolve()
        if not root.is_absolute() or root==self.binding.database.parent.resolve() or root.is_relative_to(self.binding.database.parent.resolve()):
            raise ValueError("durable evidence must be outside run workspace")

class HistoryCoordinator:
    """One host-owned lane. Event resolution and scheduler are supplied by host."""
    def __init__(self,sources,archive,index,receipts,authorize,verify_event,embed,fingerprint,batch=32):
        self.sources={x.binding.scope:x for x in sources}
        if len(self.sources)!=len(sources) or not self.sources or type(batch) is not int or not 1<=batch<=128 or not h._id(fingerprint):raise ValueError("invalid configuration")
        self.archive=archive;self.index=index;self.receipts=receipts;self.authorize=authorize
        self.verify_event=verify_event;self.embed=embed;self.fingerprint=fingerprint;self.batch=batch
        self.cursors={};self.lock=threading.Lock()
    def _process(self,source,run):
        b=source.binding;scope=b.scope;h._allow(self.authorize,scope,"index")
        snapshot=self.archive.sync(b,run,self.authorize);spec=index_record(snapshot,self.fingerprint)
        ensure_index(spec,self.index,self.receipts,self.embed,lambda:h._allow(self.authorize,scope,"index"))
        h._allow(self.authorize,scope,"index")
        try: evidence=verify_retained(snapshot["record"],source.retained_root)
        except h.HistoryHold:return {"run_id":run,"archive_sha256":snapshot["sha256"],"index":"verified","retained":False,"cleanup":"HOLD"}
        return {"run_id":run,"archive_sha256":snapshot["sha256"],"index":"verified","retained":True,"evidence":evidence,"cleanup":"HOLD_E_REQUIRED"}
    def tick(self):
        if not self.lock.acquire(False):return {"status":"HOLD","runs":[]}
        out=[]
        try:
            for scope,source in self.sources.items():
                try: ids=scan_runs(source.binding,self.cursors.get(scope),self.batch,self.authorize)
                except (h.HistoryDenied,h.HistoryHold):continue
                if not ids:self.cursors[scope]=None
                for run in ids:
                    try:out.append(self._process(source,run))
                    except (h.HistoryDenied,h.HistoryHold):out.append({"run_id":run,"cleanup":"HOLD"})
                    self.cursors[scope]=run
            return {"status":"checked","runs":out}
        finally:self.lock.release()
    def notify(self,event_id):
        if not self.lock.acquire(False):return {"cleanup":"HOLD"}
        try:
            binding=self.verify_event(event_id)
            if not isinstance(binding,tuple) or len(binding)!=2 or binding[0] not in self.sources:raise h.HistoryDenied("unbound event")
            scope,run=binding;h._run_id(run)
            return self._process(self.sources[scope],run)
        finally:self.lock.release()
    def enqueue_event(self,event_id,queue,*,before_pending=None):
        """Project the exact native revision into PostgreSQL and return its job.
        This is not a cleanup attestation and performs no embedding.
        """
        binding=self.verify_event(event_id)
        if not isinstance(binding,tuple) or len(binding)!=2 or binding[0] not in self.sources:raise h.HistoryDenied("unbound event")
        scope,run=binding;h._run_id(run)
        if queue.scope!=scope or queue.fingerprint!=self.fingerprint:raise h.HistoryDenied("queue binding mismatch")
        h._allow(self.authorize,scope,"index")
        snapshot=self.archive.sync(self.sources[scope].binding,run,self.authorize)
        return queue.enqueue(snapshot,before_pending=before_pending)
    def attest(self,scope,run):
        """Read-only w.r.t. source. Freshly verify the archived snapshot and index after source deletion."""
        h._allow(self.authorize,scope,"index")
        if scope not in self.sources:raise h.HistoryDenied("unbound source")
        snapshot=self.archive.latest(scope,run,self.authorize);spec=index_record(snapshot,self.fingerprint)
        verify_index(spec,self.index,self.receipts)
        evidence=verify_retained(snapshot["record"],self.sources[scope].retained_root)
        h._allow(self.authorize,scope,"index")
        return {"run_id":run,"archive_sha256":snapshot["sha256"],"evidence":evidence,"index":"verified","retained":True,"cleanup":"HOLD_E_REQUIRED"}
    def search(self,scope,run,vector,limit=5):
        h._allow(self.authorize,scope,"index")
        if scope not in self.sources:raise h.HistoryDenied("unbound source")
        spec=index_record(self.archive.latest(scope,run,self.authorize),self.fingerprint)
        result=[]
        for ident,doc,metadata,distance in self.index.query(spec,vector,limit):
            if not isinstance(metadata,dict) or not isinstance(distance,(float,int)) or not math.isfinite(distance):raise h.HistoryHold("invalid search hit")
            snap=self.archive.lookup(scope,metadata.get("run_id"),metadata.get("archive_sha256"),self.authorize)
            expected=index_record(snap,self.fingerprint)
            if ident!=expected["id"] or doc!=expected["document"] or metadata!=expected["metadata"]:raise h.HistoryHold("unverified search provenance")
            verify_index(expected,self.index,self.receipts)
            result.append({"snapshot":snap,"distance":distance})
        h._allow(self.authorize,scope,"index")
        return result
