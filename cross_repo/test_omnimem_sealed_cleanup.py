import io,json
from types import SimpleNamespace
import pytest
from tools import omnimem_run_history as h, omnimem_history_sync as s
from tools.omnimem_cleanup_binding import CleanupBinding,CleanupAuthority
from nova_core.state.store import StoreConfig,open_store
from nova_core.run_cleanup import CleanupHold,RunCleanup,digest
SCOPE=h.Scope("profile","project","source","repo")
SHA="a"*40;REF="refs/heads/approved"
@pytest.fixture
def case(tmp_path):
    native=tmp_path/"native";native.mkdir()
    db=native/"registry.db";arts=native/"artifacts"
    st=open_store(StoreConfig(f"sqlite:///{db}",arts,2,db),"rel-demo")
    run=st.claim_run(SCOPE.repo_id,"op-1");proof=st.put_artifact(io.BytesIO(b"proof"))
    st.append_event(run,1,"published",{"sha":SHA,"ref":REF,"evidence":proof,"duplicate":False})
    keep=tmp_path/"durable";keep.mkdir();(keep/proof).write_bytes((arts/proof).read_bytes())
    binding=h.SourceBinding(SCOPE,db,arts,("src/",)); source=s.HistorySource(binding,keep)
    resources=[{"kind":"volume","id":"fixture","identity":{"owner":"owned"}}]
    lease=CleanupBinding(source,run,"op-1","rel-demo","lease-1",digest(resources),"released")
    yield st,run,proof,source,resources,lease
    st.close()
def test_unsealed_active_never_eligible(case):
    st,run,_,source,*_=case
    assert h.read_snapshot(source.binding,run,lambda *_:True)["record"]["archive_ready"] is False
def test_native_seal_before_cleanup_and_then_finalization(case,tmp_path):
    st,run,proof,source,res,lease=case
    st.seal_published_run_for_cleanup(run,lease.lease_id,lease.inventory_sha256)
    snap=h.read_snapshot(source.binding,run,lambda *_:True)
    rec=snap["record"]
    assert rec["status"]=="active" and rec["archive_ready"] is True
    assert rec["events"][-1]["kind"]=="publication_sealed"
    assert s.verify_retained(rec,source.retained_root)==[proof]
    co=SimpleNamespace(sources={SCOPE:source},authorize=lambda *_:True,
        archive=SimpleNamespace(latest=lambda *_:snap),
        attest=lambda *_:{"run_id":run,"archive_sha256":snap["sha256"],"evidence":[proof],"index":"verified","retained":True,"cleanup":"HOLD_E_REQUIRED"})
    m={"run_id":run,"archive_sha256":snap["sha256"],"commit":SHA,"ref":REF,"resources":res,"terminal":"publication_sealed"}
    auth=CleanupAuthority(lease,lambda _:lease,co)
    assert auth.verify(m)["terminal"]=="publication_sealed"
    class Port:
        present=True
        def validate(self,r):return self.present
        def remove(self,r):self.present=False
    port=Port(); journal=tmp_path/"journal";journal.mkdir()
    receipt=RunCleanup(journal,lambda _:m,auth.verify,lambda _:port).finish(run)
    assert receipt["status"]=="COMPLETE" and not port.present
    st.complete_archived_cleanup(run,m,receipt)
    final=h.read_snapshot(source.binding,run,lambda *_:True)
    assert final["record"]["status"]=="completed" and final["record"]["archive_ready"]
    assert final["record"]["events"][:rec["watermark"]]==rec["events"]
def test_wrong_lease_seal_denied(case):
    st,run,proof,source,res,lease=case
    st.seal_published_run_for_cleanup(run,"other",lease.inventory_sha256)
    snap=h.read_snapshot(source.binding,run,lambda *_:True)
    co=SimpleNamespace(sources={SCOPE:source},authorize=lambda *_:True)
    auth=CleanupAuthority(lease,lambda _:lease,co)
    with pytest.raises(CleanupHold):
        auth.verify({"run_id":run,"archive_sha256":snap["sha256"],"commit":SHA,"ref":REF,"resources":res,"terminal":"publication_sealed"})
