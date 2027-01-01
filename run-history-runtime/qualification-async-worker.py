"""Real PG/Chroma + anchored RC result journal + stopped Podman workers.
The container payload is deterministic Node; this is not a Codex inference."""
import hashlib,json,os,subprocess,sys,uuid
from datetime import datetime,timezone
from pathlib import Path
from tools import omnimem_run_history as h, omnimem_history_sync as s
from tools.omnimem_worker_history import WorkerArchive,WORKER_SCHEMA
from tools.omnimem_history_queue import IndexQueue,QUEUE_SCHEMA
from nova_core.runtime.archive_pending import ArchivePending
from nova_runcontrol.result_podman import FixturePodman,FixtureError,durable,canonical_json,sha,require
from nova_runcontrol.core import RunControlCore
from nova_runcontrol.store import WriterStore
from nova_runcontrol.daemon import FileAnchor
from nova_runcontrol.contract import result_grant_digest

R=Path(os.environ["OM_E2B_ROOT"]).resolve()
ART=R/"workers"; EVID=R/"durable"; DB=R/"journal"; ANCHOR=R/"anchor.json"
SCOPE=h.Scope("profile-e2b2","project-e2b2","worker-source-e2b2","local/fixture")
IMAGE="docker.io/library/node:24-alpine"; IMAGE_ID="a014356ac290deb1b3b77b4fc574dee9fe24f6dda5edca85aaf6dbaf19d3d5d8"
RUNNER="iris-async-worker-reader"
def check(ok,label):
    assert ok,label
    print("PASS",label,flush=True)
def cmd(*args,ok=(0,),input=None):
    p=subprocess.run(args,input=input,capture_output=True,timeout=60)
    if p.returncode not in ok:raise FixtureError(args[0]+" "+str(p.returncode)+" "+p.stderr.decode()[:100])
    return p
def core(adapter=None,authority=None):
    return RunControlCore(WriterStore(DB,anchor=FileAnchor(ANCHOR)),clock=lambda:datetime.now(timezone.utc).isoformat(),
        result_authority=authority or (lambda _:None),result_evidence=adapter.evidence if adapter else (lambda *args:None))
def archive():
    import psycopg
    def connect():return psycopg.connect("host=pg dbname=postgres user=history_writer",connect_timeout=3)
    index=s.ChromaHistory("http://chroma:8000");receipts=s.IndexReceipts(connect)
    authorize=lambda scope,op:scope==SCOPE
    embed=lambda _:[0.2,0.3,1/3]
    worker=WorkerArchive(SCOPE,"owner",EVID,connect,index,receipts,authorize,embed,"fixture-v1")
    def lookup(scope,rid,digest):
        h._allow(authorize,scope,"lookup")
        snap=worker.lookup(rid)
        if snap["sha256"]!=digest:raise h.HistoryHold("digest mismatch")
        return snap
    worker.queue=IndexQueue(connect,SCOPE,"fixture-v1",lookup,index,receipts,embed,authorize)
    return worker
def dbinit():
    import psycopg
    with psycopg.connect("host=pg dbname=postgres user=postgres") as c:
        c.execute(WORKER_SCHEMA);c.execute(s.INDEX_SCHEMA);c.execute(QUEUE_SCHEMA);c.execute("CREATE ROLE history_writer LOGIN")
        c.execute("GRANT SELECT, INSERT ON om_worker_history,om_run_history_index,om_run_history_vector,om_history_index_job TO history_writer");c.execute("GRANT UPDATE(status,attempts) ON om_history_index_job TO history_writer");c.execute("GRANT USAGE,SELECT ON SEQUENCE om_history_index_job_seq_seq TO history_writer")
def worker_archive(rid):
    a=archive()
    try: print(json.dumps({"digest":a(core(),rid,ART/rid/"stdout.raw")}))
    except ArchivePending as exc:print(json.dumps({"pending":exc.binding}))
def drain():print(json.dumps(archive().queue.drain_once()))
def attest(rid):
    a=archive(); print(a.attest(rid))
class Engine(FixturePodman):
    """Actual Podman port with fixture-specific exact identity inspection."""
    def __init__(self): self.artifacts=ART
    def _call(self,args,data=b"",deadline=None,ok=(0,)):
        p=cmd("podman",*args,ok=ok,input=data)
        return p.returncode,p.stdout,p.stderr
    def _inspect(self,receipt,terminal=False):
        obj=json.loads(self._call(["container","inspect",receipt["container_id"]])[1])[0]
        require(obj["Id"]==receipt["container_id"] and obj["Image"].removeprefix("sha256:")==IMAGE_ID
            and obj["Name"].lstrip("/")=="om-async-worker-"+receipt["run_id"]
            and obj["Config"]["Labels"]["io.nova.runcontrol.grant"]==receipt["grant_digest"],"identity mismatch")
        state=obj["State"]
        require(not state["Running"] and state["Pid"]==0 and
                (state["Status"]=="exited" if terminal else state["Status"] in ("created","configured")),
                "state mismatch")
        return state
def runner(phase,rid=None):
    args=["docker","exec","-i",RUNNER,"python","/qualification-worker.py",phase]
    if rid:args.append(rid)
    return cmd(*args).stdout.decode().strip()
def callback(c,rid,path):
    assert c.result_status(rid)["state"]=="CHECKPOINTED"
    response=json.loads(runner("archive",rid))
    if "pending" in response:
        raise ArchivePending(**response["pending"])
    return response["digest"]
def run(resume=False):
    from test_result_podman import make_grant
    if not resume:
        ART.mkdir(mode=0o700);EVID.mkdir(mode=0o700)
        runner("dbinit")
    a=Engine();records=[]
    for i in range(1):
        if resume and i==0:
            rid=next(ART.iterdir()).name
            current=core().result_status(rid)
            assert current["state"] in ("CHECKPOINTED","COMPLETED")
            g=current["grant"];dg=current["grant_digest"];cap=current["capture"];cid=cap["container_id"];d=ART/rid
            check((not a._absent(cid))==(current["state"]=="CHECKPOINTED"),"original_worker_recovered_no_redispatch")
        else:
            g=make_grant();g["task_id"]="T"+str(i+1);g["attempt_digest"]=str(i+1)*64;g["request_id"]=str(i+1)*32
            g["reservation_id"]=str(uuid.uuid4());g["receipt_sha"]=str(i+1)*64;g["result_ref"]="attempt:"+g["attempt_digest"]
            # Native valid grant and anchored journal; no provider calls.
            dg=result_grant_digest(g);c=core(a,lambda d:g if d==dg else None)
            admission=c.admit_result(g);rid=admission["run_id"];assert c.result_dispatch_intent(rid)["may_dispatch"]
            d=ART/rid;d.mkdir(mode=0o700)
            _,cid,_=a._call(["create","--pull=never","--name","om-async-worker-"+rid,"--label","io.nova.runcontrol.grant="+dg,
                "--label","io.nova.test=om-async-worker-270101","--network","none","--read-only",IMAGE,"node","-e","console.log('synthetic worker "+str(i+1)+"')"])
            cid=cid.decode().strip()
            rec={"run_id":rid,"grant_digest":dg,"attempt_digest":g["attempt_digest"],"container_id":cid,
                 "image_digest":g["image_digest"],"limits":g["limits"]}
            # image digest in the grant is fixture contract; inspect checks actual pinned lab image.
            durable(d/"receipt.json",canonical_json(rec));c.result_record_receipt(rid,rec)
            exitcode,raw,err=a._call(["start","--attach",cid]);assert exitcode==0
            durable(d/"stdout.raw",raw);durable(d/"stderr.raw",err)
            cap={k:rec[k] for k in ("run_id","grant_digest","attempt_digest","container_id")}|{
                "raw_sha":sha(raw),"raw_bytes":len(raw),"exit_code":0,"result_ref":g["result_ref"],"terminal":True}
            durable(d/"capture.json",canonical_json(cap));c.result_record_capture(rid,cap)
            check(c.result_status(rid)["state"]=="CHECKPOINTED" and not a._absent(cid),"terminal_native_worker_"+str(i+1))
            try:a.finish_cleanup(c,rid,archive_worker=callback)
            except ArchivePending as exc:
                ident=exc.index_id
                check(exc.phase=="worker","native_worker_archive_pending")
            else:raise AssertionError("pending passed cleanup")
            check(not a._absent(cid) and c.result_status(rid)["state"]=="CHECKPOINTED","actual_stopped_worker_preserved")
            try:a.finish_cleanup(c,rid)
            except FixtureError:pass
            else:raise AssertionError("legacy bypass")
            check(not a._absent(cid),"queued_archive_cannot_downgrade")
            result=json.loads(runner("drain"))
            check(result["index_id"]==ident and result["status"]=="done","persisted_queue_worker_attested")
        # Fresh host and native journal; same worker, no dispatch.
        a=Engine();c=core(a,lambda d:g if d==dg else None)
        completed=a.finish_cleanup(c,rid,archive_worker=callback)
        check(completed["state"]=="COMPLETED" and a._absent(cid),"archive_then_actual_nonforce_remove_"+str(i+1))
        digest=json.loads((d/"archive-intent.json").read_text())["archive_sha256"]
        check(runner("attest",rid)==digest,"pg_chroma_and_retained_readback_"+str(i+1))
        check(a.finish_cleanup(c,rid,archive_worker=callback)==completed,"idempotent_cleanup_"+str(i+1))
        records.append({"run_id":rid,"container_id":cid,"archive_sha256":digest,"capture_sha":cap["raw_sha"]})
    (R/"records.json").write_text(json.dumps(records))
    # All worker containers are gone, and individual durable evidence retained.
    check(not cmd("podman","ps","-a","-q","--filter","label=io.nova.test=om-async-worker-270101").stdout.strip(),"all_workers_released")
    for x in records:
        raw=ART/x["run_id"]/"stdout.raw";raw.unlink()
        check(runner("attest",x["run_id"])==x["archive_sha256"],"archive_independent_of_worker_stdout_"+x["run_id"][:8])
def restart_check():
    for x in json.loads((R/"records.json").read_text()):
        check(runner("attest",x["run_id"])==x["archive_sha256"],"post_restart_"+x["run_id"][:8])
if __name__=="__main__":
    phase=sys.argv[1]
    if phase=="dbinit":dbinit()
    elif phase=="archive":worker_archive(sys.argv[2])
    elif phase=="drain":drain()
    elif phase=="attest":attest(sys.argv[2])
    elif phase=="run":run()
    elif phase=="resume":run(True)
    elif phase=="restart":restart_check()
