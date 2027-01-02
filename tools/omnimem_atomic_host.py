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
                  chroma_tenant="default_tenant",chroma_database="default_database",background=False):
    if not (type(background) is bool and isinstance(scope,h.Scope) and isinstance(worker_scope,h.Scope)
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
    worker=WorkerArchive(worker_scope,owner,captures,connect,index,receipts,authorize,embed,fingerprint)
    queue=None
    if background:
        from tools.omnimem_history_queue import IndexQueue
        def lookup_run(sc,rid,digest):
            return coordinator.archive.lookup(sc,rid,digest,authorize)
        def lookup_worker(sc,rid,digest):
            if sc!=worker_scope:raise h.HistoryDenied("worker scope mismatch")
            snap=worker.lookup(rid)
            if snap["sha256"]!=digest:raise h.HistoryHold("worker archive digest mismatch")
            return snap
        queue=IndexQueue(connect,scope,fingerprint,lookup_run,index,receipts,embed,authorize)
        worker.queue=IndexQueue(connect,worker_scope,fingerprint,lookup_worker,index,receipts,embed,authorize)
    return {"archive_worker":worker,"archive_run":AtomicFinalizer(source,coordinator,journal,queue)}

def build_archive_campaign_host(*,archive_config,pod,seed_home,result_key,proof_key,issuer_key,
                                companion,observe_quota,campaign_root,proof_root,recovery_policy=None,recovery_quiescent=None):
    """Compose the real Linux host, with both archive ports mandatory.

    Operator supplies already-authorized store, project and private storage.
    Return the cancel port separately for AtomicCampaign.request_cancel;
    no provider dispatch or service initialization occurs here.
    """
    from nova_core.private_pilot.atomic_campaign_linux import LinuxAtomicCampaignHost
    from nova_core.private_pilot.atomic_host_ports import CancelRequests,RegisteredTerminalProof
    from nova_core.private_pilot.registered_terminal_recovery import RegisteredTerminalRecovery
    root=_private(Path(archive_config["temporary_root"]),True)
    durable=_private(Path(archive_config["durable_root"]),True)
    pod=_private(Path(pod),True)
    campaign_root=_private(Path(campaign_root),True)
    if not (pod!=root and campaign_root!=root and pod.is_relative_to(root)
            and campaign_root.is_relative_to(root) and Path(proof_root)==Path.home()
            and h._id(companion) and callable(observe_quota)):
        raise h.HistoryHold("unbound campaign host directories")
    _disjoint(pod,campaign_root)
    ports=archive_ports(**archive_config)
    cancel=CancelRequests(durable/"cancel")
    prove=RegisteredTerminalProof(campaign_root,proof_root)
    if (recovery_policy is None)!=(recovery_quiescent is None):
        raise h.HistoryHold("recovery requires policy and prior proof cleanup attestation")
    recovery=None if recovery_policy is None else RegisteredTerminalRecovery(proof_root,recovery_policy,recovery_quiescent)
    host=LinuxAtomicCampaignHost(archive_config["store"],pod,seed_home,result_key,proof_key,issuer_key,
        archive_config["owner"],companion,observe_quota,prove,**ports,
        cancel_requested=cancel,require_archive=True,terminal_recovery=recovery)
    if archive_config.get("background",False):
        from tools.omnimem_archive_scheduler import ArchiveScheduler
        host.archive_scheduler=ArchiveScheduler(ports["archive_worker"],ports["archive_run"])
    return host,cancel
