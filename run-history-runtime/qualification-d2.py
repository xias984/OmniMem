"""Isolated native SQLite -> PostgreSQL -> Chroma path, synthetic vectors only."""
import io,json,os,shutil
from pathlib import Path
import psycopg
from nova_core.state.store import StoreConfig,open_store
from tools import omnimem_run_history as h
from tools import omnimem_history_sync as s
ROOT=Path("/lab"); DB=ROOT/"native"/"registry.sqlite"; ARTS=DB.parent/"artifacts"
RETAINED=ROOT/"durable"; SCOPE=h.Scope("profile-a","project-a","source-a","repo-a")
FOREIGN=h.Scope("profile-b","project-b","source-b","repo-b")
EMBED="fixture-v1"; SHA="b"*40
def conn():return psycopg.connect("host=pg dbname=postgres user=history_writer")
def check(cond,label):
    assert cond,label
    print("PASS",label,flush=True)
def source(scope):return s.HistorySource(h.SourceBinding(scope,DB,ARTS,("src/",)),RETAINED)
def setup(allowed,events,embeds):
    def embed(text):
        embeds.append(text)
        return [0.2,0.3,1/3]
    return s.HistoryCoordinator([source(SCOPE),source(FOREIGN)],h.PostgresHistoryArchive(conn),s.ChromaHistory("http://chroma:8000"),s.IndexReceipts(conn),
                                lambda scope,op:scope in allowed,lambda eid:events.get(eid),embed,EMBED,batch=1)
def phase1():
    DB.parent.mkdir();RETAINED.mkdir()
    store=open_store(StoreConfig(f"sqlite:///{DB}",ARTS,4,DB),"rel-demo")
    run=store.claim_run("repo-a","op-success");fail=store.claim_run("repo-b","op-failure")
    proof=b"synthetic authorized durable evidence"; digest=store.put_artifact(io.BytesIO(proof))
    store.append_event(run,1,"task_confirmed",{"task":"T01","files":{"src/a.py":"private synthetic source"},"verified_paths":["src/a.py"]})
    store.append_event(run,2,"published",{"sha":SHA,"ref":"refs/heads/approved","evidence":digest,"duplicate":False})
    store.append_event(run,3,"publication_cleanup",{"sha":SHA});store.complete_published_run(run)
    store.append_event(fail,1,"task_verification_failed",{"task":"T02","reason":"private"});store.suspend_run(fail);store.close()
    allowed={SCOPE,FOREIGN};events={"receipt-1":(SCOPE,run)};embeds=[]
    co=setup(allowed,events,embeds)
    try:co.notify("unbound")
    except h.HistoryDenied:print("PASS untrusted_event_denied",flush=True)
    else:raise AssertionError("event accepted")
    first=co.notify("receipt-1")
    check(first["index"]=="verified" and first["cleanup"]=="HOLD" and not first["retained"],"missing_durable_evidence_holds")
    check(len(embeds)==1 and "private synthetic source" not in embeds[0],"metadata_only_embedding")
    (RETAINED/digest).write_bytes(proof) # only exact synthetic artifact, no real transfer
    result=co.notify("receipt-1")
    check(result["retained"] and result["evidence"]==[digest] and result["cleanup"]=="HOLD_E_REQUIRED" and len(embeds)==1,"repeat_no_embedding_verified")
    batch=co.tick()["runs"]
    check({x["run_id"] for x in batch}=={run,fail},"missed_event_reconciled")
    check(next(x for x in batch if x["run_id"]==fail)["cleanup"]=="HOLD","suspended_failure_holds")
    check(len(embeds)==2,"one_embedding_per_snapshot")
    check(co.search(SCOPE,run,[0.2,0.3,1/3])[0]["snapshot"]["record"]["run_id"]==run,"semantic_hit_exact_provenance")
    allowed.remove(SCOPE)
    try:co.attest(SCOPE,run)
    except h.HistoryDenied:print("PASS revocation",flush=True)
    else:raise AssertionError("revoked")
    allowed.add(SCOPE)
    co.lock.acquire()
    try:check(co.tick()["status"]=="HOLD" and co.notify("receipt-1")["cleanup"]=="HOLD","single_lane")
    finally:co.lock.release()
    # Synthetic source workspace removed only after archive and retained proof.
    shutil.rmtree(DB.parent)
    check(co.attest(SCOPE,run)==result,"after_source_removal")
    (ROOT/"proof.json").write_text(json.dumps({"run":run,"fail":fail,"digest":digest,"result":result}))
def phase2():
    p=json.loads((ROOT/"proof.json").read_text()); allowed={SCOPE,FOREIGN};embeds=[]
    co=setup(allowed,{},embeds)
    check(co.attest(SCOPE,p["run"])==p["result"] and not embeds,"postgres_chroma_restart")
    check(co.search(SCOPE,p["run"],[0.2,0.3,1/3])[0]["snapshot"]["sha256"]==p["result"]["archive_sha256"],"search_after_restart")
    try:co.attest(FOREIGN,p["fail"])
    except h.HistoryHold:print("PASS failed_run_still_held",flush=True)
    else:raise AssertionError("failure attested")
    ev=RETAINED/p["digest"];original=ev.read_bytes();ev.write_bytes(b"tamper")
    try:co.attest(SCOPE,p["run"])
    except h.HistoryHold:print("PASS altered_evidence_detected",flush=True)
    else:raise AssertionError("altered evidence")
    ev.write_bytes(original)
    # Corrupt index with mismatched metadata, prove no false receipt.
    snap=co.archive.latest(SCOPE,p["run"],co.authorize);spec=s.index_record(snap,EMBED)
    co.index._post(co.index._collection(spec["collection"])+"/upsert",{"ids":[spec["id"]],"documents":[spec["document"]],
                  "metadatas":[{**spec["metadata"],"project_id":"altered"}],"embeddings":[[0.2,0.3,1/3]]})
    try:co.attest(SCOPE,p["run"])
    except h.HistoryHold:print("PASS corrupted_index_detected",flush=True)
    else:raise AssertionError("index corruption accepted")
if __name__=="__main__":{"phase1":phase1,"phase2":phase2}[os.environ["OM_HISTORY_PHASE"]]()
