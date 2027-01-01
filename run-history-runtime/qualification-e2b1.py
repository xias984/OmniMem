"""E2B1 lab: native sealed publication, real host custody, live archive and E1."""
import io,json,os,subprocess,sys,uuid
from pathlib import Path
from nova_core.run_cleanup import CleanupHold,GitWorktreePort,PodmanResourcePort,RunCleanup,digest
from nova_core.runtime.custody import Custody
from tools import omnimem_run_history as h, omnimem_history_sync as s
from tools.omnimem_cleanup_binding import CleanupBinding,CleanupAuthority

ROOT=Path(os.environ["OM_E2B_ROOT"]).resolve()
DB=ROOT/"native"/"registry.sqlite"; ARTS=DB.parent/"artifacts"; RETAINED=ROOT/"durable"; CUSTODY=ROOT/"custody.sqlite"
SCOPE=h.Scope("profile-e2b","project-e2b","source-e2b","repo-e2b")
OP="op-e2b"; RELEASE="rel-e2b"; EMBED="fixture-v1"; VEC=[0.2,0.3,1/3]
BASE="docker.io/library/node:24-alpine";BASE_ID="a014356ac290deb1b3b77b4fc574dee9fe24f6dda5edca85aaf6dbaf19d3d5d8"
RUNNER="om-e2b1-270101-reader"
def read(name):return json.loads((ROOT/name).read_text())
def write(name,value):(ROOT/name).write_text(json.dumps(value,sort_keys=True))
def check(value,label):
    assert value,label
    print("PASS",label,flush=True)
def cmd(*args):
    return subprocess.check_output(args,stderr=subprocess.PIPE,text=True,timeout=60).strip()
def git(repo,*args):return cmd("git","-C",str(repo),*args)
def pod(*args):return cmd("podman",*args)
def store():
    from nova_core.state.store import StoreConfig,open_store
    return open_store(StoreConfig(f"sqlite:///{DB}",ARTS,1,DB),RELEASE)
def coord():
    import psycopg
    def connect():return psycopg.connect("host=pg dbname=postgres user=history_writer")
    source=s.HistorySource(h.SourceBinding(SCOPE,DB,ARTS,("src/",)),RETAINED)
    def authorize(scope,op):return scope==SCOPE
    def event(e):return (SCOPE,read("run.json")["run"]) if e=="host-publication" else None
    return s.HistoryCoordinator([source],h.PostgresHistoryArchive(connect),s.ChromaHistory("http://chroma:8000"),
        s.IndexReceipts(connect),authorize,event,lambda _:VEC,EMBED)
def init():
    DB.parent.mkdir();RETAINED.mkdir()
    st=store();run=st.claim_run(SCOPE.repo_id,OP);st.close()
    write("run.json",{"run":run,"token":uuid.uuid4().hex+uuid.uuid4().hex,"nonce":uuid.uuid4().hex})
def publish():
    run=read("run.json")["run"]; p=read("publication.json"); st=store()
    proof=b"synthetic authorized durable evidence E2B1"
    d=st.put_artifact(io.BytesIO(proof))
    st.append_event(run,1,"task_confirmed",{"task":"E2B1","files":{"src/a.py":"synthetic"},"verified_paths":["src/a.py"]})
    st.append_event(run,2,"published",{"sha":p["commit"],"ref":p["ref"],"evidence":d,"duplicate":False})
    co=coord(); b=co.sources[SCOPE].binding
    check(not h.read_snapshot(b,run,co.authorize)["record"]["archive_ready"],"published_without_seal_not_eligible")
    acquired=Custody.read_archive_seal(CUSTODY,run)
    assert acquired and not acquired["closed"]
    st.seal_published_run_for_cleanup(run,acquired["nonce"],acquired["inventory_sha256"]);st.close()
    fresh=h.read_snapshot(b,run,co.authorize);assert fresh["record"]["status"]=="active"
    write("snapshot.json",{"sha256":fresh["sha256"],"artifact":d})
    check(fresh["record"]["archive_ready"] and fresh["record"]["events"][-1]["kind"]=="publication_sealed","sealed_execution_archive_ready_before_cleanup")
def archive():
    co=coord();run=read("run.json")["run"];d=read("snapshot.json")["artifact"]
    (RETAINED/d).write_bytes((ARTS/d).read_bytes())
    proof=co.notify("host-publication")
    check(proof["retained"] and proof["cleanup"]=="HOLD_E_REQUIRED","precleanup_archive_and_index_attested")
    write("attestation.json",proof)
def verify():
    co=coord();source=co.sources[SCOPE];r=read("run.json")
    inv=digest(read("inventory.json"))
    def resolver(run):
        current=Custody.read_archive_seal(CUSTODY,run)
        if current is None or current["closed"]:return None
        return CleanupBinding(source,run,OP,RELEASE,current["nonce"],current["inventory_sha256"],"released")
    expected=CleanupBinding(source,r["run"],OP,RELEASE,r["nonce"],inv,"released")
    try:print(json.dumps(CleanupAuthority(expected,resolver,co).verify(json.load(sys.stdin))))
    except CleanupHold:print("null")
def finalize():
    run=read("run.json")["run"];co=coord();b=co.sources[SCOPE].binding
    before=h.read_snapshot(b,run,co.authorize)
    check(before["record"]["status"]=="active" and before["record"]["archive_ready"],"native_still_held_after_engine_removal")
    assert Custody.read_archive_seal(CUSTODY,run)["closed"]
    st=store()
    st.complete_archived_cleanup(run,read("manifest.json"),read("result.json"))
    st.complete_archived_cleanup(run,read("manifest.json"),read("result.json"))
    st.close()
    after=h.read_snapshot(b,run,co.authorize)
    check(after["record"]["status"]=="completed" and after["record"]["events"][:before["record"]["watermark"]]==before["record"]["events"],"native_terminal_after_actual_receipt")
    result=co.notify("host-publication")
    check(result["archive_sha256"]==after["sha256"] and result["retained"],"final_revision_archived")
    write("final-attestation.json",result)
def lookup():
    co=coord(); run=read("run.json")["run"]; pre=co.archive.lookup(SCOPE,run,read("snapshot.json")["sha256"],co.authorize)
    final=co.archive.latest(SCOPE,run,co.authorize)
    check(pre["record"]["status"]=="active" and pre["record"]["events"][-1]["kind"]=="publication_sealed","precleanup_snapshot_retained_after_restart")
    check(final["record"]["status"]=="completed" and co.attest(SCOPE,run)==read("final-attestation.json"),"final_snapshot_retained_after_restart")
    write("pre-record.json",pre);write("final-record.json",final)
def runner(phase,manifest=None):
    cmdline=["docker","exec","-i","-e","OM_E2B_ROOT="+str(ROOT),RUNNER,"python","/om/run-history-runtime/qualification-e2b1.py",phase]
    result=subprocess.run(cmdline,input=None if manifest is None else json.dumps(manifest),text=True,capture_output=True,timeout=60,check=True)
    return result.stdout.strip()
def acquire():
    x=read("run.json");run=x["run"];token=x["token"]; name="nova-run-"+run
    custody=Custody(CUSTODY,"e2b1-fixture");custody.begin(run,x["nonce"])
    repo=ROOT/"repo";repo.mkdir();git(repo,"init","-b","main")
    git(repo,"-c","user.name=test","-c","user.email=test@local.invalid","commit","--allow-empty","-m","base")
    wr=ROOT/"worktrees";wr.mkdir();wt=wr/run
    git(repo,"worktree","add","-b","runs/e2b1",str(wt),"HEAD")
    (wt/"src").mkdir();(wt/"src/a.py").write_text("synthetic")
    git(wt,"add","src/a.py");git(wt,"-c","user.name=test","-c","user.email=test@local.invalid","commit","-m","candidate")
    sha=git(wt,"rev-parse","HEAD");ref="refs/heads/runs/e2b1";write("publication.json",{"commit":sha,"ref":ref})
    port=PodmanResourcePort(run,token);gp=GitWorktreePort(repo,wr)
    labels=["--label","com.novaos.runcontrol.run_id="+run,"--label","com.novaos.runcontrol.cleanup_owned="+token]
    assert pod("image","inspect",BASE,"--format","{{.Id}}").removeprefix("sha256:")==BASE_ID
    cid=pod("create","--pull","never","--network","none","--name",name+"-e2b1",*labels,BASE,"true")
    write("owned.json",[{"kind":"container","id":cid}])
    resources=[gp.capture(wt,sha,ref),port.capture("container",cid,created_this_run=True)]
    write("inventory.json",resources);custody.seal_for_archive_cleanup(run,x["nonce"],digest(resources))
def host_test():
    x=read("run.json");run=x["run"];res=read("inventory.json")
    gp=GitWorktreePort(ROOT/"repo",ROOT/"worktrees");port=PodmanResourcePort(run,x["token"])
    def select(k):return gp if k=="worktree" else port
    m={"run_id":run,"archive_sha256":read("snapshot.json")["sha256"],**read("publication.json"),"resources":res,"terminal":"publication_sealed"}
    write("manifest.json",m);(ROOT/"journal").mkdir()
    c=Custody(CUSTODY,"e2b1-fixture")
    def verifier(m): return json.loads(runner("verify",m))
    co=RunCleanup(ROOT/"journal",lambda _:m,verifier,select)
    def present():return all(select(r["kind"]).validate(r) for r in res)
    def legacy(_):raise AssertionError("legacy cleanup must never be reached")
    try:c.close(run,legacy)
    except OSError:check(present(),"real_custody_refuses_legacy_cleanup")
    else:raise AssertionError("legacy admitted")
    try:c.close_archived(run,m,lambda _:co.finish(run))
    except OSError:check(present() and not c.archive_seal(run)["closed"],"missing_archive_holds_real_lease")
    else:raise AssertionError("archiveless cleanup admitted")
    print(runner("archive"),flush=True)
    receipt=c.close_archived(run,m,lambda _:co.finish(run))
    check(receipt["status"]=="COMPLETE" and len(receipt["removed"])==2 and all(not select(r["kind"]).validate(r) for r in res),"real_custody_archive_cleanup_2_resources")
    check(Custody(CUSTODY,"e2b1-fixture").close_archived(run,m,legacy)==receipt,"durable_custody_restart_replay")
    check(git(ROOT/"repo","rev-parse",m["ref"])==m["commit"] and pod("image","inspect",BASE,"--format","{{.Id}}").removeprefix("sha256:")==BASE_ID,"retained_branch_commit_base_image")
    write("result.json",receipt)
if __name__=="__main__":
    {"init":init,"publish":publish,"archive":archive,"verify":verify,"finalize":finalize,"lookup":lookup,"acquire":acquire,"test":host_test}[sys.argv[1]]()
