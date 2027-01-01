import hashlib
from pathlib import Path
import pytest
from tools import omnimem_run_history as h
from tools import omnimem_worker_history as w

SCOPE=h.Scope("profile","project","worker-source","local/repo")
RID="11111111-1111-4111-8111-111111111111"
NATIVE="22222222-2222-4222-8222-222222222222"
RAW=b"private result bytes"
def native():
    common={"run_id":RID,"grant_digest":"a"*64,"attempt_digest":"b"*64,"container_id":"c"*64}
    return {"run_id":RID,"state":"CHECKPOINTED","mode":"result-only","grant_digest":"a"*64,
        "grant":{"owner_id":"owner","repository":"local/repo","native_run_id":NATIVE,
            "task_id":"T1","attempt_digest":"b"*64,"plan_digest":"d"*64,"base_commit":"e"*40,
            "result_ref":"attempt:"+"b"*64,"provider_profile":"codex","model":"m","effort":"medium"},
        "receipt":common|{"image_digest":"f"*64},
        "capture":common|{"raw_sha":hashlib.sha256(RAW).hexdigest(),"raw_bytes":len(RAW),"exit_code":0,
                          "result_ref":"attempt:"+"b"*64,"terminal":True}}
def test_projection_worker_not_project_success():
    n=native()
    value=w.project_worker(SCOPE,"owner",RID,n)
    r=value["record"]
    assert r["kind"]=="runcontrol-worker-v1" and r["native_run_id"]==NATIVE
    assert r["archive_ready"] is True and r["project_published"] is False
    assert RAW.decode() not in str(r) and "grant" not in r
    n["capture"]["exit_code"]=7
    assert w.project_worker(SCOPE,"owner",RID,n)["record"]["exit_code"]==7
@pytest.mark.parametrize("mutate",[
    lambda n:n.update(state="RUNNING"),lambda n:n["grant"].update(owner_id="wrong"),
    lambda n:n["grant"].update(repository="other"),lambda n:n["capture"].update(grant_digest="0"*64),
    lambda n:n["capture"].update(terminal=False),lambda n:n["capture"].update(raw_bytes=-1)
])
def test_bad_native_projection_holds(mutate):
    n=native();mutate(n)
    with pytest.raises((h.HistoryDenied,h.HistoryHold)):w.project_worker(SCOPE,"owner",RID,n)
def test_retention_readback_and_tamper(tmp_path):
    root=tmp_path/"archive";root.mkdir(mode=0o700)
    src=tmp_path/"worker";src.mkdir();raw=src/"stdout.raw";raw.write_bytes(RAW);raw.chmod(0o600)
    record=w.project_worker(SCOPE,"owner",RID,native())["record"]
    w.retain_capture(root,raw,record)
    w.retain_capture(root,raw,record)
    assert w.verify_capture(root,record)==hashlib.sha256(RAW).hexdigest()
    raw.unlink()
    assert w.verify_capture(root,record)==hashlib.sha256(RAW).hexdigest()
    (root/hashlib.sha256(RAW).hexdigest()).write_bytes(b"tamper")
    with pytest.raises(h.HistoryHold):w.verify_capture(root,record)
