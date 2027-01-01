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
