"""Private Docker DB reader + host Podman/Git lab. No model or production dispatch."""
import io,json,os,subprocess,sys,uuid
from pathlib import Path
from nova_core.run_cleanup import CleanupHold,GitWorktreePort,PodmanResourcePort,RunCleanup,digest
from tools import omnimem_run_history as h, omnimem_history_sync as s
from tools.omnimem_cleanup_binding import CleanupBinding,CleanupAuthority

ROOT=Path(os.environ["OM_E2A_ROOT"]).resolve()
DB=ROOT/"native"/"registry.sqlite"; ARTS=DB.parent/"artifacts"; RETAINED=ROOT/"durable"
SCOPE=h.Scope("profile-e2a","project-e2a","source-e2a","repo-e2a")
OP="op-e2a"; RELEASE="rel-e2a"; EMBED="fixture-v1"; VEC=[0.2,0.3,1/3]
BASE="docker.io/library/node:24-alpine"
BASE_ID="a014356ac290deb1b3b77b4fc574dee9fe24f6dda5edca85aaf6dbaf19d3d5d8"
RUNNER="om-e2a-270101-reader"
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
    return open_store(StoreConfig(f"sqlite:///{DB}",ARTS,4,DB),RELEASE)
def coord():
    import psycopg
    def connect():return psycopg.connect("host=pg dbname=postgres user=history_writer")
    source=s.HistorySource(h.SourceBinding(SCOPE,DB,ARTS,("src/",)),RETAINED)
    def authorize(scope,op):return scope==SCOPE
    def event(e):return (SCOPE,read("run.json")["run"]) if e=="host-publication" else None
    return s.HistoryCoordinator([source],h.PostgresHistoryArchive(connect),s.ChromaHistory("http://chroma:8000"),
        s.IndexReceipts(connect),authorize,event,lambda _:VEC,EMBED)
def binding() : return coord().sources[SCOPE]
def lease(data,source):
    return CleanupBinding(source,data["run_id"],data["operation_id"],data["release_id"],data["lease_id"],data["inventory_sha256"],data["lease_state"])
def init():
    DB.parent.mkdir();RETAINED.mkdir()
    with_store=store()
    run=with_store.claim_run(SCOPE.repo_id,OP);with_store.close()
    write("run.json",{"run":run,"token":uuid.uuid4().hex+uuid.uuid4().hex})
def publish():
    run=read("run.json")["run"]; p=read("publication.json"); st=store()
    proof=b"synthetic authorized durable evidence E2A"
    d=st.put_artifact(io.BytesIO(proof))
    st.append_event(run,1,"task_confirmed",{"task":"E2A","files":{"src/a.py":"synthetic"},"verified_paths":["src/a.py"]})
    st.append_event(run,2,"published",{"sha":p["commit"],"ref":p["ref"],"evidence":d,"duplicate":False})
    st.append_event(run,3,"publication_cleanup",{"sha":p["commit"]});st.complete_published_run(run);st.close()
    co=coord();fresh=h.read_snapshot(co.sources[SCOPE].binding,run,co.authorize)
    write("snapshot.json",{"sha256":fresh["sha256"],"artifact":d})
def archive():
    co=coord(); run=read("run.json")["run"]; d=read("snapshot.json")["artifact"]
    result=co.notify("host-publication")
    check(result["cleanup"]=="HOLD" and not result["retained"],"missing_retained_proof_holds")
    (RETAINED/d).write_bytes((ARTS/d).read_bytes())
    result=co.notify("host-publication");check(result["retained"] and result["cleanup"]=="HOLD_E_REQUIRED","archive_and_index_verified")
    write("attestation.json",result)
def corruption(restore=False):
    co=coord();run=read("run.json")["run"]; snap=co.archive.latest(SCOPE,run,co.authorize)
    spec=s.index_record(snap,EMBED); metadata=spec["metadata"] if restore else {**spec["metadata"],"project_id":"wrong"}
    co.index._post(co.index._collection(spec["collection"])+"/upsert",
                    {"ids":[spec["id"]],"documents":[spec["document"]],"metadatas":[metadata],"embeddings":[VEC]})
def verify():
    co=coord(); source=co.sources[SCOPE]
    authority=CleanupAuthority(lease(read("acquisition.json"),source),lambda _:lease(read("lease.json"),source),co)
    try:print(json.dumps(authority.verify(json.load(sys.stdin))))
    except CleanupHold:print("null")
def lookup():
    co=coord();run=read("run.json")["run"];p=read("attestation.json")
    check(co.attest(SCOPE,run)==p,"archive_retained_exact_after_cleanup_restart")
    hit=co.search(SCOPE,run,VEC)[0]["snapshot"]
    check(hit["sha256"]==p["archive_sha256"] and hit["record"]["status"]=="completed","history_lookup_after_cleanup_restart")
def runner(phase,manifest=None):
    cmdline=["docker","exec","-i","-e","OM_E2A_ROOT="+str(ROOT),RUNNER,"python","/om/run-history-runtime/qualification-e2a.py",phase]
    result=subprocess.run(cmdline,input=None if manifest is None else json.dumps(manifest),text=True,capture_output=True,timeout=60,check=True)
    return result.stdout.strip()
def host_acquire():
    x=read("run.json");run=x["run"];token=x["token"]; name="nova-run-"+run
    repo=ROOT/"repo";repo.mkdir();git(repo,"init","-b","main")
    git(repo,"-c","user.name=test","-c","user.email=test@local.invalid","commit","--allow-empty","-m","base")
    wr=ROOT/"worktrees";wr.mkdir();wt=wr/run
    git(repo,"worktree","add","-b","runs/e2a",str(wt),"HEAD")
    (wt/"src").mkdir();(wt/"src/a.py").write_text("synthetic")
    git(wt,"add","src/a.py");git(wt,"-c","user.name=test","-c","user.email=test@local.invalid","commit","-m","candidate")
    sha=git(wt,"rev-parse","HEAD");ref="refs/heads/runs/e2a"
    write("publication.json",{"commit":sha,"ref":ref})
    port=PodmanResourcePort(run,token);gp=GitWorktreePort(repo,wr)
    labels=["--label","com.novaos.runcontrol.run_id="+run,"--label","com.novaos.runcontrol.cleanup_owned="+token]
    assert pod("image","inspect",BASE,"--format","{{.Id}}").removeprefix("sha256:")==BASE_ID
    created=[]
    def record(kind,ident):
        created.append({"kind":kind,"id":ident});write("owned.json",created);return ident
    seed=record("container",pod("create","--pull","never","--network","none","--name",name+"-seed",*labels,BASE,"true"))
    tag="localhost/"+name+":temporary"
    img=record("image",pod("commit","--change","LABEL com.novaos.runcontrol.run_id="+run,"--change","LABEL com.novaos.runcontrol.cleanup_owned="+token,seed,tag).removeprefix("sha256:"))
    vol=record("volume",pod("volume","create",*labels,name+"-volume"))
    netname=name+"-network";pod("network","create","--internal",*labels,netname)
    net=record("network",pod("network","inspect",netname,"--format","{{.ID}}"))
    child=record("container",pod("create","--pull","never","--network",netname,"--name",name+"-child",*labels,"-v",vol+":/data",tag,"true"))
    resources=[gp.capture(wt,sha,ref),*[port.capture(k,v,created_this_run=True) for k,v in [("container",seed),("container",child),("volume",vol),("network",net),("image",img)]]]
    write("inventory.json",resources)
    acq={"run_id":run,"operation_id":OP,"release_id":RELEASE,"lease_id":uuid.uuid4().hex,"inventory_sha256":digest(resources),"lease_state":"released"}
    write("acquisition.json",acq);write("lease.json",acq)
def host_test():
    x=read("run.json");run=x["run"];resources=read("inventory.json")
    gp=GitWorktreePort(ROOT/"repo",ROOT/"worktrees");port=PodmanResourcePort(run,x["token"])
    def select(k):return gp if k=="worktree" else port
    m={"run_id":run,"archive_sha256":read("snapshot.json")["sha256"],**read("publication.json"),"resources":resources}
    write("manifest.json",m)
    (ROOT/"journal").mkdir(exist_ok=True)
    def verifier(m): return json.loads(runner("verify",m))
    co=RunCleanup(ROOT/"journal",lambda _:m,verifier,select)
    def all_present():return all(select(r["kind"]).validate(r) for r in resources)
    check(co.finish(run)["status"]=="HOLD" and all_present(),"missing_archive_no_deletion")
    print(runner("archive"),flush=True)
    runner("corrupt")
    check(co.finish(run)["status"]=="HOLD" and all_present(),"corrupt_index_no_deletion")
    runner("restore")
    lease_data=read("lease.json");write("lease.json",{**lease_data,"lease_id":"foreign"})
    check(co.finish(run)["status"]=="HOLD" and all_present(),"lease_mismatch_no_deletion")
    write("lease.json",lease_data)
    result=co.finish(run)
    check(result["status"]=="COMPLETE" and len(result["removed"])==len(resources),"native_binding_cleanup_complete")
    check(all(not select(r["kind"]).validate(r) for r in resources),"no_owned_compute_residue")
    check(git(ROOT/"repo","rev-parse",m["ref"])==m["commit"] and pod("image","inspect",BASE,"--format","{{.Id}}").removeprefix("sha256:")==BASE_ID,"retained_commit_branch_and_shared_image")
    check(RunCleanup(ROOT/"journal",lambda _:m,verifier,select).finish(run)==result,"receipt_replay_idempotent")
    write("result.json",result)
if __name__=="__main__":
    {"init":init,"publish":publish,"archive":archive,"verify":verify,"corrupt":corruption,"restore":lambda:corruption(True),
     "lookup":lookup,"acquire":host_acquire,"test":host_test}[sys.argv[1]]()
