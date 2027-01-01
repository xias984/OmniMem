"""Actual NovaCore store + PostgreSQL archive qualification. Isolated fixture only."""
import io,json,os,shutil
from pathlib import Path
import psycopg
from nova_core.state.store import StoreConfig,open_store
from tools import omnimem_run_history as h

ROOT=Path("/lab")
DSN="host=om-sync-d1-pg dbname=postgres user=history_writer"
SCOPE=h.Scope("profile-a","project-a","source-a","repo-a")
PERMIT=lambda scope,op: scope==SCOPE
SHA="a"*40

def check(condition,label):
    assert condition,label
    print("PASS",label,flush=True)
def conn(): return psycopg.connect(DSN)
def phase1():
    src=ROOT/"native"; src.mkdir()
    db=src/"registry.sqlite"; arts=src/"artifacts"
    store=open_store(StoreConfig(f"sqlite:///{db}",arts,2,db),"rel-demo")
    run=store.claim_run("repo-a","op-success"); fail=store.claim_run("repo-failure","op-failure")
    digest=store.put_artifact(io.BytesIO(b"private synthetic evidence"))
    store.append_event(run,1,"task_confirmed",{"task":"T01","files":{"src/a.py":"synthetic private code"},"verified_paths":["src/a.py"]})
    store.append_event(run,2,"published",{"sha":SHA,"ref":"refs/heads/approved","evidence":digest,"duplicate":False})
    store.append_event(run,3,"publication_cleanup",{"sha":SHA})
    store.complete_published_run(run)
    store.append_event(fail,1,"task_verification_failed",{"task":"T02","reason":"private error text"})
    store.suspend_run(fail);store.close()
    bind=h.SourceBinding(SCOPE,db,arts,("src/",))
    other=h.Scope("profile-a","project-b","source-b","repo-failure")
    otherbind=h.SourceBinding(other,db,arts,("src/",))
    allow=lambda s,o:s in (SCOPE,other)
    archive=h.PostgresHistoryArchive(conn)
    r=archive.sync(bind,run,allow)
    check(r["record"]["archive_ready"] and r["sha256"]==h.digest_record(r["record"]),"native_completed")
    check(r["record"]["events"][1]["artifact"]["sha256"]==digest,"native_evidence_hash")
    check("private" not in json.dumps(r["record"]),"no_raw_payload")
    f=archive.sync(otherbind,fail,allow)
    check(f["record"]["status"]=="suspended" and not f["record"]["archive_ready"],"failure_held")
    check(archive.sync(bind,run,allow)==r,"duplicate_idempotent")
    check(archive.lookup(SCOPE,run,r["sha256"],allow)==r,"exact_lookup")
    try: archive.lookup(other,run,r["sha256"],allow)
    except h.HistoryDenied: print("PASS scope_isolation",flush=True)
    else: raise AssertionError("foreign lookup accepted")
    try: archive.sync(bind,run,lambda s,o: o=="read")
    except h.HistoryDenied: print("PASS archive_denied",flush=True)
    else: raise AssertionError("archive accepted")
    # Real migration role forbids DDL/delete, not a mock.
    with conn() as c:
        check(c.execute("select count(*) from om_run_history").fetchone()[0]==2,"two_durable_rows")
        check(not c.execute("select has_table_privilege(current_user,'om_run_history','DELETE')").fetchone()[0],"least_privilege")
    # Only fixture workspace removed; prove metadata remains recoverable.
    shutil.rmtree(src)
    check(not src.exists() and archive.lookup(SCOPE,run,r["sha256"],allow)==r,"after_workspace_removal")
    (ROOT/"proof.json").write_text(json.dumps({"run":run,"digest":r["sha256"],"failure":fail,"failure_digest":f["sha256"]}))
def phase2():
    p=json.loads((ROOT/"proof.json").read_text())
    archive=h.PostgresHistoryArchive(conn)
    r=archive.lookup(SCOPE,p["run"],p["digest"],PERMIT)
    check(r["record"]["events"][1]["commit"]==SHA,"restart_exact_lookup")
    other=h.Scope("profile-a","project-b","source-b","repo-failure")
    f=archive.lookup(other,p["failure"],p["failure_digest"],lambda s,o:s==other)
    check(f["record"]["archive_ready"] is False,"restart_failure_held")
    check(archive.latest(SCOPE,p["run"],PERMIT)==r,"latest_verified")
    # New synthetic native registry to prove incremental, append-only snapshots.
    src=ROOT/"incremental"; src.mkdir()
    db=src/"registry.sqlite"; arts=src/"artifacts"
    store=open_store(StoreConfig(f"sqlite:///{db}",arts,2,db),"rel-demo")
    run=store.claim_run("repo-a","op-incremental")
    store.append_event(run,1,"task_verification_failed",{"task":"T03","reason":"not exported"})
    bind=h.SourceBinding(SCOPE,db,arts,("src/",))
    first=archive.sync(bind,run,PERMIT)
    store.append_event(run,2,"resume",{"operation_id":"op","decision":"resume"})
    second=archive.sync(bind,run,PERMIT)
    check(second["record"]["watermark"]==2 and first!=second and archive.lookup(SCOPE,run,first["sha256"],PERMIT)==first,
          "incremental_preserves_old_snapshot")
    check(archive.latest(SCOPE,run,PERMIT)==second,"latest_incremental")
    store.suspend_run(run);store.close()
    third=archive.sync(bind,run,PERMIT)
    check(third["record"]["status"]=="suspended" and third["record"]["watermark"]==2 and archive.latest(SCOPE,run,PERMIT)==third,
          "state_transition_same_watermark")
    try:
        h.PostgresHistoryArchive(lambda: (_ for _ in ()).throw(OSError("synthetic outage"))).sync(bind,run,PERMIT)
    except h.HistoryHold: print("PASS unavailable_archive_holds",flush=True)
    else: raise AssertionError("outage accepted")
    import sqlite3
    with sqlite3.connect(db) as dbconn: dbconn.execute("UPDATE run_events SET payload=? WHERE run_id=? AND seq=1",
        (json.dumps({"task":"ALTERED"}),run))
    try: archive.sync(bind,run,PERMIT)
    except h.HistoryHold: print("PASS rewritten_history_rejected",flush=True)
    else: raise AssertionError("rewrite accepted")
    check(archive.latest(SCOPE,run,PERMIT)==third,"prior_snapshot_unchanged")
    shutil.rmtree(src)
if __name__=="__main__":
    {"phase1":phase1,"phase2":phase2}[os.environ["OM_HISTORY_PHASE"]]()
