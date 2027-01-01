from dataclasses import replace
from types import SimpleNamespace
import copy
import sqlite3
import pytest
from tools import omnimem_run_history as h, omnimem_history_sync as s
from nova_core.run_cleanup import CleanupHold, digest
from test_omnimem_run_history import source,binding,RUN,FAIL,SCOPE,SHA
from tools.omnimem_cleanup_binding import CleanupBinding, CleanupAuthority

@pytest.fixture
def case(source,tmp_path):
    native=tmp_path/"native";native.mkdir()
    source=(source[0].rename(native/"state.sqlite"),source[1].rename(native/"artifacts"),source[2])
    b=binding(source)
    root=tmp_path/'durable';root.mkdir()
    (root/source[2]).write_bytes((source[1]/source[2]).read_bytes())
    registered=s.HistorySource(b,root)
    snapshot=h.read_snapshot(b,RUN,lambda *_:True)
    m={"run_id":RUN,"archive_sha256":snapshot["sha256"],"commit":SHA,"ref":"refs/heads/approved",
       "resources":[{"kind":"volume","id":"fixture","identity":{"owner":"owned"}}]}
    lease=CleanupBinding(registered,RUN,"op-1","rel-demo","lease-1",digest(m["resources"]),"released")
    co=SimpleNamespace(sources={SCOPE:registered},authorize=lambda *_:True,
        archive=SimpleNamespace(latest=lambda *_:snapshot),
        attest=lambda *_:{"run_id":RUN,"archive_sha256":snapshot["sha256"],"index":"verified",
                          "retained":True,"evidence":[source[2]],"cleanup":"HOLD_E_REQUIRED"})
    live=[lease]
    return SimpleNamespace(b=b,lease=lease,live=live,co=co,m=m,root=root,d=source[2],
                           auth=CleanupAuthority(lease,lambda _:live[0],co))
def test_exact_terminal_proof(case):
    assert case.auth.verify(case.m)=={"run_id":RUN,"archive_sha256":case.m["archive_sha256"],
            "commit":SHA,"ref":"refs/heads/approved","terminal":"completed","index":"verified","retained":True}
@pytest.mark.parametrize("field,value",[("commit","b"*40),("ref","refs/heads/other"),("archive_sha256","b"*64),("run_id",FAIL),("resources",[])])
def test_manifest_mismatch_holds(case,field,value):
    with pytest.raises(CleanupHold):case.auth.verify({**case.m,field:value})
@pytest.mark.parametrize("field,value",[("lease_id","lease-2"),("operation_id","op-2"),("release_id","rel-other"),("lease_state","active")])
def test_lease_change_holds(case,field,value):
    case.live[0]=replace(case.lease,**{field:value})
    with pytest.raises(CleanupHold):case.auth.verify(case.m)
@pytest.mark.parametrize("status",["active","suspended"])
def test_nonterminal_native_ledger_holds(case,status):
    with sqlite3.connect(case.b.database) as c:c.execute("UPDATE runs SET status=? WHERE run_id=?",(status,RUN))
    with pytest.raises(CleanupHold):case.auth.verify(case.m)
def test_foreign_source_holds(case):
    case.co.sources[SCOPE]=s.HistorySource(h.SourceBinding(SCOPE,case.b.database.parent/'other.sqlite',case.b.artifacts,case.b.path_prefixes),case.root)
    with pytest.raises(CleanupHold):case.auth.verify(case.m)
def test_archive_mismatch_holds(case):
    case.co.archive.latest=lambda *_:{"record":{},"sha256":case.m["archive_sha256"]}
    with pytest.raises(CleanupHold):case.auth.verify(case.m)
def test_index_rejection_holds(case):
    def bad(*_):raise h.HistoryHold("unverified")
    case.co.attest=bad
    with pytest.raises(CleanupHold):case.auth.verify(case.m)
def test_retention_rechecked(case):
    (case.root/case.d).write_bytes(b"tamper")
    with pytest.raises(CleanupHold):case.auth.verify(case.m)
def test_revocation_holds(case):
    case.co.authorize=lambda *_:False
    with pytest.raises(CleanupHold):case.auth.verify(case.m)
def test_lease_changed_during_attest_holds(case):
    old=case.co.attest
    def changed(*args):
        case.live[0]=replace(case.lease,lease_id="other")
        return old(*args)
    case.co.attest=changed
    with pytest.raises(CleanupHold):case.auth.verify(case.m)
