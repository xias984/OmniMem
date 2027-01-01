"""Private host composition for the archive-required atomic execution lane.

All inputs come from the trusted operator's existing host provisioning;
nothing is inferred from a request, environment fallback or model response.
Does not connect, migrate, create directories, start a worker or dispatch.
"""
from pathlib import Path
from tools import omnimem_run_history as h, omnimem_history_sync as s
from tools.omnimem_atomic_finalizer import AtomicFinalizer
from tools.omnimem_worker_history import WorkerArchive, _private

def _disjoint(a,b):
    if a==b or a.is_relative_to(b) or b.is_relative_to(a):
        raise h.HistoryHold("retention and transient roots overlap")

def archive_ports(*,store,scope,worker_scope,owner,durable_root,temporary_root,
                  path_prefixes,connect,chroma_url,authorize,embed,fingerprint,
                  chroma_tenant="default_tenant",chroma_database="default_database"):
    if not (isinstance(scope,h.Scope) and isinstance(worker_scope,h.Scope)
            and (scope.profile_id,scope.project_id,scope.repo_id)==
                (worker_scope.profile_id,worker_scope.project_id,worker_scope.repo_id)
            and scope.source_id!=worker_scope.source_id and h._id(owner)
            and callable(connect) and callable(authorize) and callable(embed)
            and h._id(fingerprint)):
        raise h.HistoryHold("incomplete or inconsistent archive binding")
    for sc in (scope,worker_scope):
        for op in ("archive","index","lookup"):
            h._allow(authorize,sc,op)
    durable=_private(Path(durable_root),True)
    temporary=_private(Path(temporary_root),True)
    _disjoint(durable,temporary)
    db=store._config.sqlite_path
    arts=store._config.artifact_dir
    if db is None or not db.is_file() or db.resolve(strict=True)!=db or not arts.is_dir() or arts.resolve(strict=True)!=arts:
        raise h.HistoryHold("native registry not pinned")
    _disjoint(durable,db.parent)
    _disjoint(durable,arts)
    retained=_private(durable/"run",True)
    captures=_private(durable/"worker",True)
    journal=_private(durable/"journal",True)
    source=s.HistorySource(h.SourceBinding(scope,db,arts,path_prefixes),retained)
    index=s.ChromaHistory(chroma_url,chroma_tenant,chroma_database)
    receipts=s.IndexReceipts(connect)
    # This resolver is private to the verified, native finalizer. No public API.
    def verify_event(run):
        h._run_id(run)
        return scope,run
    coordinator=s.HistoryCoordinator([source],h.PostgresHistoryArchive(connect),index,
        receipts,authorize,verify_event,embed,fingerprint)
    return {"archive_worker":WorkerArchive(worker_scope,owner,captures,connect,index,receipts,authorize,embed,fingerprint),
            "archive_run":AtomicFinalizer(source,coordinator,journal)}
