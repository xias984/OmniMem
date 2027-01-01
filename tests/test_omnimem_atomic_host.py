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
