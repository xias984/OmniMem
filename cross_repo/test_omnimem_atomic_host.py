from pathlib import Path
from types import SimpleNamespace
import pytest
from tools import omnimem_run_history as h, omnimem_history_sync as s
from tools import omnimem_atomic_finalizer as f, omnimem_worker_history as worker
from tools import omnimem_atomic_host as host
from nova_core.state.store import StoreConfig,open_store

@pytest.fixture
def config(tmp_path):
    native=tmp_path/"native";native.mkdir()
    db=native/"registry.sqlite";arts=native/"artifacts";arts.mkdir(mode=0o700)
    st=open_store(StoreConfig(f"sqlite:///{db}",arts,1,db),"release")
    keep=tmp_path/"durable";keep.mkdir(mode=0o700)
    for name in ("run","worker","journal"):(keep/name).mkdir(mode=0o700)
    scope=h.Scope("profile","project","run-source","repo")
    worker_scope=h.Scope("profile","project","worker-source","repo")
    cfg=dict(store=st,scope=scope,worker_scope=worker_scope,owner="owner",
             durable_root=keep,temporary_root=tmp_path/"temporary",path_prefixes=("src/",),
             connect=lambda:None,chroma_url="http://chroma:8000",authorize=lambda sc,op:sc in (scope,worker_scope),
             embed=lambda doc:[0.1,0.2],fingerprint="explicit-fixture-v1")
    cfg["temporary_root"].mkdir(mode=0o700)
    yield cfg
    st.close()

def test_required_ports_bound_to_exact_native_store(config):
    ports=host.archive_ports(**config)
    assert isinstance(ports["archive_run"],f.AtomicFinalizer)
    assert isinstance(ports["archive_worker"],worker.WorkerArchive)
    source=ports["archive_run"].source
    assert source.binding.scope==config["scope"]
    assert source.binding.database==config["store"]._config.sqlite_path
    assert source.retained_root==config["durable_root"]/"run"
    assert ports["archive_worker"].scope==config["worker_scope"]
    assert ports["archive_run"].coordinator.embed is config["embed"]

@pytest.mark.parametrize("change",["wrong_project","same_source","overlap","no_embed","denied","missing_root","symlink"])
def test_missing_or_unbound_config_refuses_before_operation(config,change):
    if change=="wrong_project":config["worker_scope"]=h.Scope("profile","other","worker-source","repo")
    elif change=="same_source":config["worker_scope"]=config["scope"]
    elif change=="overlap":config["temporary_root"]=config["durable_root"]
    elif change=="no_embed":config["embed"]=None
    elif change=="denied":config["authorize"]=lambda *_:False
    elif change=="missing_root":config["durable_root"]=config["durable_root"]/"missing"
    elif change=="symlink":
        link=config["durable_root"].parent/"alias";link.symlink_to(config["durable_root"],target_is_directory=True)
        config["durable_root"]=link
    with pytest.raises((h.HistoryDenied,h.HistoryHold,ValueError)):
        host.archive_ports(**config)

def test_operational_factory_instantiates_archive_required_linux_host(config):
    from nova_core.private_pilot.atomic_campaign_linux import LinuxAtomicCampaignHost
    from nova_core.private_pilot.atomic_host_ports import CancelRequests,RegisteredTerminalProof
    root=config["temporary_root"];pod=root/"pod";pod.mkdir(mode=0o700)
    campaign=root/"campaign";campaign.mkdir(mode=0o700)
    (config["durable_root"]/"cancel").mkdir(mode=0o700)
    host,cancel=host_factory(config,pod,campaign)
    assert isinstance(host,LinuxAtomicCampaignHost)
    assert isinstance(cancel,CancelRequests)
    assert host.cancel_requested is cancel and isinstance(host.prove,RegisteredTerminalProof)
    assert isinstance(host.archive_run,f.AtomicFinalizer) and isinstance(host.archive_worker,worker.WorkerArchive)

def host_factory(config,pod,campaign):
    return host.build_archive_campaign_host(archive_config=config,pod=pod,
        seed_home=pod/"seed",result_key=b"a"*32,proof_key=b"b"*32,issuer_key=b"c"*32,
        companion="companion",observe_quota=lambda:None,campaign_root=campaign,proof_root=Path.home())

def test_operational_factory_requires_owned_campaign_and_cancel_root(config,tmp_path):
    root=config["temporary_root"];pod=root/"pod";pod.mkdir(mode=0o700)
    campaign=root/"campaign";campaign.mkdir(mode=0o700)
    from nova_core.private_pilot.recovery_link import Uncertain
    with pytest.raises((h.HistoryHold,ValueError,Uncertain)) as e:
        host_factory(config,pod,campaign)
    # A missing cancellation directory must not silently return a legacy host.
    assert type(e.value).__name__ in ("HistoryHold","Uncertain","ValueError")
    (config["durable_root"]/"cancel").mkdir(mode=0o700)
    with pytest.raises(h.HistoryHold):host_factory(config,pod,tmp_path)

def test_background_factory_uses_same_scope_queues_and_scheduler(config):
    config["background"]=True
    ports=host.archive_ports(**config)
    wa=ports["archive_worker"];fa=ports["archive_run"]
    assert wa.queue.scope==config["worker_scope"]
    assert fa.queue.scope==config["scope"]
    assert wa.queue.fingerprint==fa.queue.fingerprint==config["fingerprint"]
    from tools.omnimem_archive_scheduler import ArchiveScheduler
    worker=ArchiveScheduler(wa,fa)
    assert worker.queues["worker"] is wa.queue and worker.queues["pre"] is worker.queues["final"] is fa.queue

def test_archival_wait_is_not_a_cleanup_receipt():
    from tools.omnimem_archive_scheduler import require_done
    from nova_core.runtime.archive_pending import ArchivePending
    for status in ("pending","running","retry"):
        with pytest.raises(ArchivePending) as err:require_done({"index_id":"a"*64,"status":status},"worker")
        assert err.value.phase=="worker" and err.value.index_id=="a"*64
    with pytest.raises(h.HistoryHold):require_done({"index_id":"a"*64,"status":"hold"},"worker")
    assert require_done({"index_id":"a"*64,"status":"done"},"worker") is None

def test_scheduler_only_continues_bound_done_job(monkeypatch):
    from tools.omnimem_archive_scheduler import ArchiveScheduler
    from nova_core.private_pilot.atomic_campaign import AtomicCampaign
    from nova_core.private_pilot.atomic_campaign_linux import LinuxAtomicCampaignHost
    campaign=object.__new__(AtomicCampaign);host=object.__new__(LinuxAtomicCampaignHost)
    scheduler=object.__new__(ArchiveScheduler);host.archive_scheduler=scheduler
    campaign.store=host.store=object();calls=[]
    state={"state":"archive_pending","archive":{"phase":"pre","index_id":"a"*64}}
    monkeypatch.setattr(campaign,"status",lambda:state)
    monkeypatch.setattr(campaign,"resume_archive",lambda execute:calls.append(execute) or {"state":"ready"})
    class Queue:
        value="pending"
        def drain_once(self):return {"status":"idle"}
        def status_or_missing(self,ident):
            assert ident=="a"*64
            return {"index_id":ident,"status":self.value,"attempts":1}
    q=Queue()
    scheduler.queues={"worker":Queue(),"pre":q,"final":q}
    for st in ("pending","running","retry","hold"):
        q.value=st;assert scheduler.tick(campaign,host)["campaign"]==state and calls==[]
    q.value="done"
    assert scheduler.tick(campaign,host)["campaign"]=={"state":"ready"} and calls==[host]
    host.store=object()
    with pytest.raises(h.HistoryDenied):scheduler.tick(campaign,host)

def test_scheduler_missing_job_is_recreated_only_in_resume_lane(monkeypatch):
    from tools.omnimem_archive_scheduler import ArchiveScheduler
    from nova_core.private_pilot.atomic_campaign import AtomicCampaign
    from nova_core.private_pilot.atomic_campaign_linux import LinuxAtomicCampaignHost
    campaign=object.__new__(AtomicCampaign);host=object.__new__(LinuxAtomicCampaignHost)
    scheduler=object.__new__(ArchiveScheduler);host.archive_scheduler=scheduler
    campaign.store=host.store=object();calls=[]
    state={"state":"archive_pending","archive":{"phase":"pre","index_id":"a"*64}}
    monkeypatch.setattr(campaign,"status",lambda:state)
    monkeypatch.setattr(campaign,"resume_archive",lambda execute:calls.append(execute) or state)
    class Queue:
        def drain_once(self):return {"status":"idle"}
        def status_or_missing(self,ident):return None
    q=Queue();scheduler.queues={"worker":q,"pre":q,"final":q}
    assert scheduler.tick(campaign,host)["campaign"]==state and calls==[host]

def test_factory_wires_registered_recovery_only_when_provisioned(config):
    from nova_core.private_pilot.registered_terminal_recovery import RegisteredTerminalRecovery
    root=config["temporary_root"];pod=root/"pod";pod.mkdir(mode=0o700)
    campaign=root/"campaign";campaign.mkdir(mode=0o700)
    (config["durable_root"]/"cancel").mkdir(mode=0o700)
    policy=lambda unit:None
    kwargs=dict(archive_config=config,pod=pod,seed_home=pod/"seed",result_key=b"a"*32,
        proof_key=b"b"*32,issuer_key=b"c"*32,companion="companion",observe_quota=lambda:None,
        campaign_root=campaign,proof_root=Path.home())
    standard,_=host.build_archive_campaign_host(**kwargs)
    assert standard.terminal_recovery is None
    with pytest.raises(h.HistoryHold):host.build_archive_campaign_host(**kwargs,recovery_policy=policy)
    configured,_=host.build_archive_campaign_host(**kwargs,recovery_policy=policy,recovery_quiescent=lambda unit,node:True)
    assert isinstance(configured.terminal_recovery,RegisteredTerminalRecovery)
    assert configured.terminal_recovery.policy_for is policy
    assert configured.archive_worker.scope==config["worker_scope"]
