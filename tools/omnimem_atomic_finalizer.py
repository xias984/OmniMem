"""Private atomic-stage archive port: durable lease, pre/post archive, verified E1 cleanup."""
import os,json,sqlite3,tempfile
from pathlib import Path
from tools import omnimem_run_history as h, omnimem_history_sync as s
from tools.omnimem_cleanup_binding import CleanupBinding,CleanupAuthority
from nova_core.run_cleanup import CleanupHold,RunCleanup,digest
from nova_core.runtime.custody import Custody

def need(ok):
    if not ok: raise CleanupHold("atomic finalization not verified")

def durable(path,data):
    if path.exists() or path.is_symlink():
        need(not path.is_symlink() and path.is_file() and path.read_bytes()==data)
        return
    fd,tmp=tempfile.mkstemp(prefix=".archive-",dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as f:f.write(data);f.flush();os.fsync(f.fileno())
        try:os.link(tmp,path)
        except FileExistsError:need(not path.is_symlink() and path.read_bytes()==data)
        d=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:os.fsync(d)
        finally:os.close(d)
    finally:os.unlink(tmp)

class AtomicFinalizer:
    def __init__(self,source,coordinator,journal_root,queue=None):
        self.source=source;self.coordinator=coordinator;self.root=Path(journal_root);self.queue=queue
        need(self.root.is_absolute() and self.root.resolve(strict=True)==self.root and self.root.is_dir())
    def _attest(self,run,phase):
        c=self.coordinator
        if self.queue is None:return c.notify(run)
        from tools.omnimem_archive_scheduler import require_done
        from nova_core.runtime.archive_pending import record_pending
        require_done(c.enqueue_event(run,self.queue,before_pending=lambda ident:record_pending(phase,ident)),phase)
        return c.attest(self.source.binding.scope,run)
    def __call__(self,store,run,pub,resource,port,nonce):
        b=self.source.binding;scope=b.scope; c=self.coordinator
        h._run_id(run);h._allow(c.authorize,scope,"archive")
        stage=Path(resource["id"]).resolve()
        need(resource["kind"]=="stage" and port.resource==resource and
             not any(p.resolve().is_relative_to(stage) for p in (self.root,b.database,b.artifacts,self.source.retained_root)))
        need(store._config.sqlite_path is not None and store._config.sqlite_path.resolve()==b.database.resolve() and
             store._config.artifact_dir.resolve()==b.artifacts.resolve())
        root=self.root/run
        if not root.exists():root.mkdir(mode=0o700)
        need(root.resolve(strict=True)==root and root.is_dir() and not root.is_symlink())
        custody=Custody(root/"custody.sqlite","atomic-stage/"+run)
        manifest_path=root/"manifest.json"
        inv=digest([resource])
        # Durable host custody corresponds to the nonce captured in the atomic stage journal.
        with sqlite3.connect(custody.path.as_uri()+"?mode=ro",uri=True) as db:
            prior=db.execute("SELECT nonce,closed FROM receipts WHERE run=?",(run,)).fetchone()
        if prior is None:custody.begin(run,nonce)
        else:need(prior[0]==nonce)
        lease=custody.archive_seal(run)
        if lease is None or not lease["closed"]:
            custody.seal_for_archive_cleanup(run,nonce,inv)
        else:need(lease["inventory_sha256"]==inv)
        terminal=pub.get("protocol")=="nova-atomic-terminal-v1"
        if terminal:
            store.seal_terminal_run_for_cleanup(run,pub,nonce,inv)
            identity={"base":pub["base"],"outcome":pub["outcome"],"terminal":"execution_sealed"}
        else:
            store.seal_published_run_for_cleanup(run,nonce,inv)
            identity={"commit":pub["sha"],"ref":pub["ref"],"terminal":"publication_sealed"}
        # Exact proof bytes go to a durable, scope-specific root; no raw model output to index.
        evidence=pub["evidence"];data=store.read_artifact(evidence)
        need(h.hashlib.sha256(data).hexdigest()==evidence)
        durable(self.source.retained_root/evidence,data)
        fresh=h.read_snapshot(b,run,c.authorize);record=fresh["record"]
        need(record["archive_ready"])
        if manifest_path.exists():
            need(not manifest_path.is_symlink())
            manifest=json.loads(manifest_path.read_text())
            need(manifest=={"run_id":run,"archive_sha256":manifest["archive_sha256"],**identity,"resources":[resource]})
        else:
            need(record["status"]=="active" and not (lease and lease["closed"]))
            att=self._attest(run,"pre")
            need(att["archive_sha256"]==fresh["sha256"] and att["retained"] is True and att["index"]=="verified")
            manifest={"run_id":run,"archive_sha256":fresh["sha256"],**identity,"resources":[resource]}
            durable(manifest_path,json.dumps(manifest,sort_keys=True,separators=(",",":")).encode())
        def resolve(rid):
            x=Custody.read_archive_seal(custody.path,rid)
            if x is None or x["closed"]:return None
            return CleanupBinding(self.source,rid,record["operation_id"],record["release_id"],x["nonce"],x["inventory_sha256"],"released")
        expected=CleanupBinding(self.source,run,record["operation_id"],record["release_id"],nonce,inv,"released")
        authority=CleanupAuthority(expected,resolve,c)
        cleanup=RunCleanup(root,lambda rid:manifest if rid==run else None,authority.verify,
            lambda kind:port if kind=="stage" else None)
        receipt=custody.close_archived(run,manifest,lambda _:cleanup.finish(run))
        need(not port.validate(resource))
        if terminal:store.complete_terminal_cleanup(run,manifest,receipt)
        else:store.complete_archived_cleanup(run,manifest,receipt)
        after=h.read_snapshot(b,run,c.authorize)
        final=self._attest(run,"final")
        need(after["record"]["status"]==(pub["outcome"] if terminal else "completed") and final["archive_sha256"]==after["sha256"] and
             final["index"]=="verified" and final["retained"] is True)
        return True
