import hashlib
import io
import json
import sqlite3
from pathlib import Path
import pytest
from tools import omnimem_run_history as h

RUN = '11111111-1111-4111-8111-111111111111'
FAIL = '22222222-2222-4222-8222-222222222222'
SCOPE = h.Scope('profile-a','project-a','source-a','repo-a')
SHA = 'a'*40
@pytest.fixture
def source(tmp_path):
    db=tmp_path/'state.sqlite'; artifacts=tmp_path/'artifacts'; artifacts.mkdir()
    raw=b'private synthetic proof'
    digest=hashlib.sha256(raw).hexdigest(); (artifacts/digest).write_bytes(raw)
    with sqlite3.connect(db) as c:
        c.executescript('''CREATE TABLE runs(run_id TEXT PRIMARY KEY,repo_id TEXT,operation_id TEXT,release_id TEXT,status TEXT);
        CREATE TABLE run_events(id INTEGER PRIMARY KEY,run_id TEXT,seq INTEGER,kind TEXT,payload TEXT,UNIQUE(run_id,seq));
        CREATE TABLE artifacts(digest TEXT PRIMARY KEY,byte_size INTEGER);''')
        c.executemany('INSERT INTO runs VALUES (?,?,?,?,?)', [(RUN,'repo-a','op-1','rel-demo','completed'),(FAIL,'repo-a','op-2','rel-demo','suspended')])
        c.execute('INSERT INTO artifacts VALUES (?,?)',(digest,len(raw)))
        for run,seq,kind,p in [(RUN,1,'task_confirmed',{'task':'T01','files':{'src/a.py':'SECRET RAW','private.key':'never'},'verified_paths':['src/a.py','private.key']}),
            (RUN,2,'published',{'sha':SHA,'ref':'refs/heads/approved','evidence':digest,'target':'secret location'}),
            (RUN,3,'publication_cleanup',{'sha':SHA}),
            (FAIL,1,'task_verification_failed',{'task':'T02','reason':'SECRET DIAGNOSTIC'})]:
            c.execute('INSERT INTO run_events(run_id,seq,kind,payload) VALUES(?,?,?,?)',(run,seq,kind,json.dumps(p)))
    return db,artifacts,digest

def binding(s):
    return h.SourceBinding(SCOPE,s[0],s[1],('src/',))
def test_projection_and_provenance(source):
    view=h.read_snapshot(binding(source),RUN,lambda scope,op: True)
    record=view['record']; assert record['status']=='completed'
    assert record['events'][0]['files']==[{'path':'src/a.py','sha256':hashlib.sha256(b'SECRET RAW').hexdigest()}]
    assert record['events'][1]['artifact']=={'sha256':source[2],'byte_size':len(b'private synthetic proof'),'verified':True}
    assert record['events'][1]['commit']==SHA
    assert record['events'][1]['ref']=='refs/heads/approved'
    assert record['archive_ready'] is True
    assert h.digest_record(record)==view['sha256']
    assert 'SECRET' not in json.dumps(record) and 'private.key' not in json.dumps(record)
def test_failure_retained_without_cleanup_claim(source):
    view=h.read_snapshot(binding(source),FAIL,lambda s,o: True)['record']
    assert view['status']=='suspended' and view['archive_ready'] is False
    assert view['events']==[{'seq':1,'kind':'task_verification_failed','task':'T02'}]
def test_revocation_and_mismatched_scope(source):
    with pytest.raises(h.HistoryDenied): h.read_snapshot(binding(source),RUN,lambda s,o: False)
    calls=iter([True,False])
    with pytest.raises(h.HistoryDenied): h.read_snapshot(binding(source),RUN,lambda s,o: next(calls))
    foreign=h.SourceBinding(h.Scope('other','other','source-a','repo-b'),source[0],source[1],('src/',))
    with pytest.raises(h.HistoryDenied): h.read_snapshot(foreign,RUN,lambda s,o: True)
def test_missing_or_corrupt_evidence_holds(source):
    (source[1]/source[2]).write_bytes(b'changed')
    with pytest.raises(h.HistoryHold): h.read_snapshot(binding(source),RUN,lambda s,o: True)
def test_gap_and_invalid_payload_hold(source):
    with sqlite3.connect(source[0]) as c:
        c.execute('DELETE FROM run_events WHERE run_id=? AND seq=2',(RUN,))
    with pytest.raises(h.HistoryHold): h.read_snapshot(binding(source),RUN,lambda s,o:True)
def test_source_not_modified(source):
    before=hashlib.sha256(source[0].read_bytes()).digest()
    h.read_snapshot(binding(source),RUN,lambda s,o:True)
    assert hashlib.sha256(source[0].read_bytes()).digest()==before
def test_unknown_source_and_no_arbitrary_paths(source):
    missing=h.SourceBinding(SCOPE,source[0].parent/'nonexistent.sqlite',source[1],('src/',))
    with pytest.raises(h.HistoryHold): h.read_snapshot(missing,RUN,lambda s,o:True)
    assert not missing.database.exists()
    with pytest.raises(ValueError): h.SourceBinding(SCOPE,source[0],source[1],('../',))
