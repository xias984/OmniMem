"""Actual atomic operational native journal and local Git, with synthetic response/proof only."""
import os,json
from pathlib import Path
from tools import omnimem_run_history as h, omnimem_history_sync as s
from tools.omnimem_atomic_finalizer import AtomicFinalizer
from nova_core.state.store import StoreConfig,open_store
from nova_core.private_pilot.atomic_operational_publication import OperationalBundleExecutor
from nova_core.private_pilot.recovery_link import Uncertain
from nova_core.run_cleanup import CleanupHold
from test_atomic_operational_publication import prepare,proof,REQ,KEY,PROOFKEY,RUNNER,ENV,CASES
import psycopg
ROOT=Path(os.environ["OM_E2B_ROOT"]).resolve()
DB=ROOT/"native"/"native.sqlite"; ARTS=ROOT/"native"/"artifacts";RETAINED=ROOT/"retained";JOURNAL=ROOT/"finalizer"
def check(ok,label):
    assert ok,label
    print("PASS",label,flush=True)
def write(name,obj):(ROOT/name).write_text(json.dumps(obj,sort_keys=True))
def read(name):return json.loads((ROOT/name).read_text())
def connect():return psycopg.connect("host=pg dbname=postgres user=history_writer",connect_timeout=3)
def coordinator(scope):
    source=s.HistorySource(h.SourceBinding(scope,DB,ARTS,("src/","tests/")),RETAINED)
    c=s.HistoryCoordinator([source],h.PostgresHistoryArchive(connect),s.ChromaHistory("http://chroma:8000"),
        s.IndexReceipts(connect),lambda sc,op:sc==scope,lambda event:(scope,event),lambda _:[.2,.3,1/3],"fixture-v1")
    return source,c
def run():
    RETAINED.mkdir(mode=0o700,exist_ok=True);JOURNAL.mkdir(mode=0o700,exist_ok=True);DB.parent.mkdir(exist_ok=True)
    with psycopg.connect("host=pg dbname=postgres user=postgres") as c:
        if c.execute("SELECT to_regclass('om_run_history')").fetchone()[0] is None:
            c.execute(h.ARCHIVE_SCHEMA);c.execute(s.INDEX_SCHEMA);c.execute("CREATE ROLE history_writer LOGIN")
            c.execute("GRANT SELECT, INSERT ON om_run_history,om_run_history_index,om_run_history_vector TO history_writer")
    store=open_store(StoreConfig(f"sqlite:///{DB}",ARTS,1,DB),"atomic-native")
    src,base,g,native,runner,record=prepare(DB.parent,store)
    scope=h.Scope("profile-final","project-final","source-final",g.scope.repository)
    source,co=coordinator(scope);root=ROOT/"bundle";calls=[]
    def prove(stage,req):calls.append(req);return proof(stage,req)
    final=AtomicFinalizer(source,co,JOURNAL)
    # First actual path holds at unavailable archive after published native event and seal.
    real_notify=co.notify
    co.notify=lambda _:(_ for _ in ()).throw(h.HistoryHold("synthetic archive outage"))
    ex=OperationalBundleExecutor(store,lambda:g,REQ,KEY,PROOFKEY,src,root,RUNNER,ENV,prove,
        expected_cases=CASES,archive_run=final)
    try:ex.run_saved()
    except h.HistoryHold:pass
    else:raise AssertionError("archive failure not held")
    pre=h.read_snapshot(source.binding,native,co.authorize)
    check(root.joinpath("stage").is_dir() and pre["record"]["archive_ready"] and pre["record"]["status"]=="active","sealed_stage_retained_on_archive_outage")
    check(pre["record"]["events"][-1]["kind"]=="publication_sealed","native_publication_seal")
    # Changed stage refuses removal, archive verified; then restore exact bytes and recover.
    co.notify=real_notify
    p=root/"stage"/g.scope.paths[0];saved=p.read_bytes();p.write_bytes(saved+b"tamper")
    try:ex.run_saved()
    except (CleanupHold,OSError,Uncertain):pass
    else:raise AssertionError("dirty stage removed")
    check(p.exists() and p.read_bytes()!=saved,"dirty_stage_is_retained")
    p.write_bytes(saved)
    ex=OperationalBundleExecutor(store,lambda:g,REQ,KEY,PROOFKEY,src,root,RUNNER,ENV,prove,
        expected_cases=CASES,archive_run=AtomicFinalizer(source,co,JOURNAL))
    result=ex.run_saved()
    check(result["state"]=="completed" and not root.joinpath("stage").exists(),"actual_stage_removed_after_verified_archive")
    check(len(calls)==len(runner.calls)==1,"no_provider_or_proof_replay")
    check(ex.run_saved()==result and len(calls)==1,"completed_recovery_idempotent")
    snap=h.read_snapshot(source.binding,native,co.authorize)
    check(snap["record"]["status"]=="completed" and snap["record"]["events"][:pre["record"]["watermark"]]==pre["record"]["events"],"pre_and_final_native_history")
    check(co.archive.lookup(scope,native,pre["sha256"],co.authorize)==pre and co.attest(scope,native)["archive_sha256"]==snap["sha256"],"pg_chroma_pre_and_final_readback")
    write("result.json",{"run":native,"scope":h.asdict(scope),"pre":pre["sha256"],"final":snap["sha256"],"result":result})
    write("pre-record.json",pre);write("final-record.json",snap);store.close()
def post_restart():
    r=read("result.json");scope=h.Scope(**r["scope"]);source,co=coordinator(scope)
    check(co.archive.lookup(scope,r["run"],r["pre"],co.authorize)==read("pre-record.json"),"pre_record_post_restart")
    check(co.archive.latest(scope,r["run"],co.authorize)==read("final-record.json") and co.attest(scope,r["run"])["archive_sha256"]==r["final"],"final_record_post_restart")
if __name__=="__main__":
    import sys
    {"run":run,"restart":post_restart}[sys.argv[1]]()
