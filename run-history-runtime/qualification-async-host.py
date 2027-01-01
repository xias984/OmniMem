"""E2D-only host composition actual PG/Chroma and native journals.
No provider, no physical worker dispatch: fresh synthetic journal and retained fixture bytes.
"""
import hashlib,json,os
from pathlib import Path
import psycopg
from tools import omnimem_run_history as h,omnimem_history_sync as s
from tools.omnimem_worker_history import WORKER_SCHEMA
from tools.omnimem_atomic_host import archive_ports
from tools.omnimem_history_queue import QUEUE_SCHEMA
from tools.omnimem_archive_scheduler import ArchiveScheduler
from nova_core.runtime.archive_pending import ArchivePending
from sqlalchemy import text
from nova_core.state.store import StoreConfig,open_store
from nova_core.private_pilot.atomic_operational_publication import OperationalBundleExecutor
from test_atomic_operational_publication import prepare,proof,REQ,KEY,PROOFKEY,RUNNER,ENV,CASES
from nova_runcontrol.core import RunControlCore
from nova_runcontrol.store import WriterStore
from nova_runcontrol.daemon import FileAnchor
from datetime import datetime,timezone
R=Path(os.environ["OM_E2D_ROOT"]).resolve()
RUN=h.Scope("profile-e2d","project-e2d","native-source","local/fixture")
WORKER=h.Scope("profile-e2d","project-e2d","worker-source","local/fixture")
DB=R/"native"/"native.sqlite"; ARTS=R/"native"/"artifacts"
def check(ok,label):
    assert ok,label
    print("PASS",label,flush=True)
def write(name,obj):(R/name).write_text(json.dumps(obj,sort_keys=True))
def read(name):return json.loads((R/name).read_text())
def connect():return psycopg.connect("host=pg dbname=postgres user=history_writer",connect_timeout=3)
def store():return open_store(StoreConfig(f"sqlite:///{DB}",ARTS,1,DB),"atomic-native")
def ports(st,allowed=lambda sc,op:sc in (RUN,WORKER)):
    # Nonsemantic, document-dependent fixture vector. No production embedding claim.
    def fixture(doc):
        b=hashlib.sha256(doc.encode()).digest()
        return [v/255.0 for v in b[:8]]
    return archive_ports(store=st,scope=RUN,worker_scope=WORKER,owner="owner",
           durable_root=R/"durable",temporary_root=R/"temp",path_prefixes=("src/","tests/"),
           connect=connect,chroma_url="http://chroma:8000",authorize=allowed,
           embed=fixture,fingerprint="e2d-fixture-sha256-v1",background=True)
def run():
    for path in (R/"native",R/"native"/"artifacts",R/"temp",R/"durable",*(R/"durable"/n for n in ("run","worker","journal"))):
        path.mkdir(mode=0o700,exist_ok=False)
    with psycopg.connect("host=pg dbname=postgres user=postgres") as c:
        c.execute(h.ARCHIVE_SCHEMA);c.execute(s.INDEX_SCHEMA);c.execute(WORKER_SCHEMA);c.execute(QUEUE_SCHEMA)
        c.execute("CREATE ROLE history_writer LOGIN")
        c.execute("GRANT SELECT, INSERT ON om_run_history,om_run_history_index,om_worker_history,om_run_history_vector,om_history_index_job TO history_writer");c.execute("GRANT UPDATE(status,attempts) ON om_history_index_job TO history_writer");c.execute("GRANT USAGE,SELECT ON SEQUENCE om_history_index_job_seq_seq TO history_writer")
    st=store(); src,base,g,native,runner,record=prepare(DB.parent,st)
    assert g.scope.repository==RUN.repo_id
    ports_actual=ports(st); final=ports_actual["archive_run"]; wa=ports_actual["archive_worker"]
    # Prior retained synthetic bytes, new explicitly synthetic native journal.
    # A copied old journal must NOT be reanchored: root identity is bound.
    from test_result_podman import make_grant
    from nova_runcontrol.contract import result_grant_digest
    old=read("worker-fixture/records.json")[0]; fixture=R/"worker-fixture"
    raw=R/"temp"/"stdout.raw"
    raw.write_bytes((fixture/"durable"/old["capture_sha"]).read_bytes()); raw.chmod(0o600)
    grant=make_grant();grant.update(native_run_id=native,base_commit=base)
    dg=result_grant_digest(grant); observed={}
    rc=RunControlCore(WriterStore(R/"native"/"rc-journal",anchor=FileAnchor(R/"native"/"rc-anchor.json")),
        clock=lambda:datetime.now(timezone.utc).isoformat(),
        result_authority=lambda d:grant if d==dg else None,
        result_evidence=lambda kind,rid,d:observed.get(kind) if d==dg else None)
    rid=rc.admit_result(grant)["run_id"]
    assert rc.result_dispatch_intent(rid)["may_dispatch"]
    receipt={"run_id":rid,"grant_digest":dg,"attempt_digest":grant["attempt_digest"],
             "container_id":"a"*64,"image_digest":grant["image_digest"],"limits":grant["limits"]}
    observed["receipt"]=receipt;rc.result_record_receipt(rid,receipt)
    capture={k:receipt[k] for k in ("run_id","grant_digest","attempt_digest","container_id")}|{
        "raw_sha":hashlib.sha256(raw.read_bytes()).hexdigest(),"raw_bytes":raw.stat().st_size,
        "exit_code":0,"result_ref":grant["result_ref"],"terminal":True}
    observed["capture"]=capture;rc.result_record_capture(rid,capture)
    check(rc.result_status(rid)["state"]=="CHECKPOINTED","fresh_anchored_synthetic_worker_no_real_dispatch")
    scheduler=ArchiveScheduler(wa,final)
    def pending(call,phase):
        try:call()
        except ArchivePending as exc:
            check(exc.phase==phase,phase+"_pending_exact")
            return exc.index_id
        raise AssertionError("archive unexpectedly completed")
    ident=pending(lambda:wa(rc,rid,raw),"worker")
    check(raw.exists() and rc.result_status(rid)["state"]=="CHECKPOINTED" and wa.queue.status(ident)["status"]=="pending","worker_retained_while_pending")
    # Fresh host/queue instance: job survives loss of the original caller.
    ports_actual=ports(st);final=ports_actual["archive_run"];wa=ports_actual["archive_worker"]
    scheduler=ArchiveScheduler(wa,final)
    check(scheduler.drain()["worker"]["status"]=="done","worker_durable_scheduler")
    wd=wa(rc,rid,raw)
    check(wa.attest(rid)==wd and wa.lookup(rid)["record"]["project_published"] is False,"factory_worker_archive_verified")
    raw.unlink()
    calls=[]
    def prove(stage,req):calls.append(req);return proof(stage,req)
    def executor(final):
        return OperationalBundleExecutor(st,lambda:g,REQ,KEY,PROOFKEY,src,R/"temp"/"bundle",RUNNER,ENV,prove,
            expected_cases=CASES,archive_run=final)
    ex=executor(final)
    pre=pending(ex.run_saved,"pre")
    stage=R/"temp"/"bundle"/"stage"
    check(stage.exists() and src.exists() and len(calls)==1,"stage_retained_until_receipt")
    with st._engine.connect() as c:
        check(c.execute(text("SELECT status FROM runs WHERE run_id=:n"),{"n":native}).scalar_one()=="active","native_active_before_cleanup")
    # Simulate lost worker acknowledgement after claim: persisted queue state
    # will recover without another model proof.
    with connect() as c:c.execute("UPDATE om_history_index_job SET status='running',attempts=1 WHERE index_id=%s",(pre,))
    check(scheduler.drain()["run"]=={"index_id":pre,"status":"done","attempts":2},"pre_claim_recovered")
    # Independent host reattachment, no stage proof invocation.
    ports_actual=ports(st);final=ports_actual["archive_run"];wa=ports_actual["archive_worker"]
    scheduler=ArchiveScheduler(wa,final)
    post=pending(executor(final).run_saved,"final")
    check(not stage.exists() and len(calls)==1,"stage_removed_after_pre_attestation")
    check(final.queue.status(post)["status"]=="pending","final_receipt_queued")
    check(scheduler.drain()["run"]["status"]=="done","final_archive_scheduler")
    result=executor(final).run_saved()
    check(result["state"]=="completed" and not stage.exists(),"final_archive_before_campaign_completion")
    check(len(calls)==len(runner.calls)==1 and executor(final).run_saved()==result,"same_publication_and_proof_no_replay")
    snap=h.read_snapshot(final.source.binding,native,final.coordinator.authorize)
    check(snap["record"]["status"]=="completed" and final.coordinator.attest(RUN,native)["archive_sha256"]==snap["sha256"],"factory_run_verified")
    check(wa.attest(rid)==wd,"worker_archive_independent_of_source")
    with connect() as c:
        check(c.execute("SELECT COUNT(*) FROM om_worker_history").fetchone()[0]==1 and c.execute("SELECT COUNT(*) FROM om_run_history").fetchone()[0]==2,"one_worker_two_run_snapshots")
    try:ports(st,lambda *_:False)
    except h.HistoryDenied:check(True,"revoked_scope_refuses_factory")
    else:raise AssertionError("revocation ignored")
    write("result.json",{"run":native,"run_digest":snap["sha256"],"worker":rid,"worker_digest":wd,"commit":result["commit"]})
    write("run-record.json",snap);write("worker-record.json",wa.lookup(rid));st.close()
def restart():
    st=store(); p=ports(st); x=read("result.json")
    f=p["archive_run"]; w=p["archive_worker"]
    check(f.coordinator.attest(RUN,x["run"])["archive_sha256"]==x["run_digest"],"native_run_archive_post_restart")
    check(w.attest(x["worker"])==x["worker_digest"],"worker_archive_post_restart")
    check(f.coordinator.archive.latest(RUN,x["run"],f.coordinator.authorize)==read("run-record.json") and w.lookup(x["worker"])==read("worker-record.json"),"both_snapshots_exact_post_restart")
    st.close()
if __name__=="__main__":
    import sys
    {"run":run,"restart":restart}[sys.argv[1]]()
