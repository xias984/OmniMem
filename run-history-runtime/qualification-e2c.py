"""Actual native terminal history, stage cleanup, PG/Chroma; no new model."""
import os,json,base64,hashlib
from pathlib import Path
from tools import omnimem_run_history as h, omnimem_history_sync as s
from tools.omnimem_atomic_finalizer import AtomicFinalizer
from nova_core.state.store import StoreConfig,open_store,SequenceConflict
from nova_core.private_pilot.atomic_operational_publication import OperationalBundleExecutor
from nova_core.private_pilot.recovery_link import Uncertain
from test_atomic_operational_publication import prepare,proof,REQ,KEY,PROOFKEY,RUNNER,ENV,CASES,git
import psycopg
ROOT=Path(os.environ["OM_E2C_ROOT"]).resolve()
def check(ok,label):
    assert ok,label
    print("PASS",label,flush=True)
def write(path,obj):path.write_text(json.dumps(obj,sort_keys=True))
def read(path):return json.loads(path.read_text())
def connect():return psycopg.connect("host=pg dbname=postgres user=history_writer",connect_timeout=3)
def coordinator(r,scope):
    source=s.HistorySource(h.SourceBinding(scope,r/"native"/"native.sqlite",r/"native"/"artifacts",("src/","tests/")),r/"retained")
    c=s.HistoryCoordinator([source],h.PostgresHistoryArchive(connect),s.ChromaHistory("http://chroma:8000"),
        s.IndexReceipts(connect),lambda sc,op:sc==scope,lambda event:(scope,event),lambda _:[.2,.3,1/3],"fixture-v1")
    return source,c
def run_one(outcome):
    r=ROOT/outcome;r.mkdir();(r/"native").mkdir();(r/"retained").mkdir(mode=0o700);(r/"finalizer").mkdir(mode=0o700)
    db=r/"native"/"native.sqlite";arts=r/"native"/"artifacts"
    store=open_store(StoreConfig(f"sqlite:///{db}",arts,1,db),"atomic-native")
    src,base,g,native,runner,record=prepare(r/"native",store)
    scope=h.Scope("profile-e2c","project-"+outcome,"source-e2c",g.scope.repository)
    source,co=coordinator(r,scope);root=r/"bundle";calls=[]
    def prove(stage,req):
        calls.append(req)
        if outcome=="unknown":raise Uncertain("lost proof acknowledgement")
        e=proof(stage,req);e.update(exit_code=1,failed=1,passed=1)
        return e
    final=AtomicFinalizer(source,co,r/"finalizer")
    real_notify=co.notify
    co.notify=lambda _:(_ for _ in ()).throw(h.HistoryHold("synthetic archive outage"))
    cancel=[outcome=="cancelled"]
    ex=OperationalBundleExecutor(store,lambda:g,REQ,KEY,PROOFKEY,src,root,RUNNER,ENV,prove,
        expected_cases=CASES,archive_run=final,cancel_requested=lambda:cancel[0])
    try:ex.run_saved()
    except (Uncertain,h.HistoryHold):pass
    else:raise AssertionError("unverified terminal")
    pre=h.read_snapshot(source.binding,native,co.authorize)
    if outcome=="unknown":
        check(pre["record"]["status"]=="active" and pre["record"]["archive_ready"] is False and root.joinpath("stage").is_dir(),"unknown_not_archive_ready")
        cancel[0]=True;co.notify=real_notify
        try:ex.run_saved()
        except Uncertain:pass
        else:raise AssertionError("UNKNOWN cleaned")
        check(root.joinpath("stage").is_dir() and len(calls)==1,"unknown_neither_replay_nor_cancel_cleanup")
        write(r/"result.json",{"run":native,"status":"UNKNOWN","snapshot":pre,"stage_hashes":{str(p.relative_to(root/"stage")):hashlib.sha256(p.read_bytes()).hexdigest() for p in (root/"stage").rglob("*") if p.is_file()}})
        store.close();return
    check(root.joinpath("stage").is_dir() and pre["record"]["status"]=="active" and pre["record"]["archive_ready"] is True,outcome+"_archive_outage_holds")
    seal=pre["record"]["events"][-1]
    check(seal["kind"]=="execution_sealed" and seal["outcome"]==outcome and not any(e["kind"]=="published" for e in pre["record"]["events"]),outcome+"_not_publication")
    artifact=seal["artifact"]["sha256"];body=json.loads((r/"retained"/artifact).read_bytes())
    original={p:(root/"stage"/p).read_bytes() for p in g.scope.paths}
    check({p:base64.b64decode(v) for p,v in body["candidate"].items()}==original,outcome+"_candidate_retained")
    try:store.append_event(native,pre["record"]["watermark"]+1,"task_confirmed",{})
    except SequenceConflict:pass
    else:raise AssertionError("sealed ledger mutable")
    check(True,outcome+"_seal_blocks_mutation")
    co.notify=real_notify
    result=ex.run_saved()
    check(result["state"]==outcome and result["commit"] is None and not root.joinpath("stage").exists()
          and not root.joinpath("publication").exists() and git(src,"rev-parse","HEAD")==base,outcome+"_stage_removed_base_unchanged")
    check(ex.run_saved()==result and len(calls)==(1 if outcome=="failed" else 0) and len(runner.calls)==1,outcome+"_idempotent_no_replay")
    snap=h.read_snapshot(source.binding,native,co.authorize)
    check(snap["record"]["status"]==outcome and snap["record"]["events"][:pre["record"]["watermark"]]==pre["record"]["events"],outcome+"_native_terminal")
    check(co.archive.lookup(scope,native,pre["sha256"],co.authorize)==pre and co.attest(scope,native)["archive_sha256"]==snap["sha256"],outcome+"_archive_readback")
    write(r/"result.json",{"run":native,"scope":h.asdict(scope),"pre":pre["sha256"],"final":snap["sha256"],"result":result,"artifact":artifact})
    write(r/"pre-record.json",pre);write(r/"final-record.json",snap);store.close()
def run():
    with psycopg.connect("host=pg dbname=postgres user=postgres") as c:
        c.execute(h.ARCHIVE_SCHEMA);c.execute(s.INDEX_SCHEMA);c.execute("CREATE ROLE history_writer LOGIN")
        c.execute("GRANT SELECT, INSERT ON om_run_history,om_run_history_index,om_run_history_vector TO history_writer")
    for outcome in ("failed","cancelled","unknown"):run_one(outcome)
def restart():
    for outcome in ("failed","cancelled"):
        r=ROOT/outcome;x=read(r/"result.json");scope=h.Scope(**x["scope"]);source,co=coordinator(r,scope)
        check(co.archive.lookup(scope,x["run"],x["pre"],co.authorize)==read(r/"pre-record.json") and co.archive.latest(scope,x["run"],co.authorize)==read(r/"final-record.json") and co.attest(scope,x["run"])["archive_sha256"]==x["final"],outcome+"_recover_after_restart")
if __name__=="__main__":
    import sys
    {"run":run,"restart":restart}[sys.argv[1]]()
