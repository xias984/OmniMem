import hashlib, json
from pathlib import Path
import sqlite3
import pytest
from tools import omnimem_run_history as h
from tools import omnimem_history_sync as s
from test_omnimem_run_history import source,binding,RUN,FAIL,SCOPE

def test_bounded_scan_only_registered_repo(source):
    b=binding(source)
    assert s.scan_runs(b,None,1,lambda sc,op:True)==[RUN]
    assert s.scan_runs(b,RUN,1,lambda sc,op:True)==[FAIL]
    assert s.scan_runs(b,FAIL,1,lambda sc,op:True)==[]
    with pytest.raises(h.HistoryDenied):s.scan_runs(b,None,1,lambda sc,op:False)
def test_retention_readback_never_uses_workspace(source,tmp_path):
    b=binding(source)
    record=h.read_snapshot(b,RUN,lambda sc,op:True)['record']
    root=tmp_path/'durable';root.mkdir()
    with pytest.raises(h.HistoryHold):s.verify_retained(record,root)
    (root/source[2]).write_bytes((source[1]/source[2]).read_bytes())
    assert s.verify_retained(record,root)==[source[2]]
    (root/source[2]).write_bytes(b'tampered')
    with pytest.raises(h.HistoryHold):s.verify_retained(record,root)
def test_index_identity_separates_scope_and_revision(source):
    b=binding(source); a=h.read_snapshot(b,RUN,lambda sc,op:True)
    rec=s.index_record(a,"fixture-v1")
    assert str(a['sha256']) in rec['document'] and 'SECRET' not in rec['document']
    assert rec['id']==s.index_record(a,"fixture-v1")['id']
    assert rec['id']!=s.index_record(a,"fixture-v2")['id']
    assert s.index_record(a,"fixture-v2")['collection']!=rec['collection']
def test_incomplete_run_never_archive_attested(source,tmp_path):
    record=h.read_snapshot(binding(source),FAIL,lambda sc,op:True)['record']
    with pytest.raises(h.HistoryHold):s.verify_retained(record,tmp_path)

def test_read_index_missing_never_creates(monkeypatch,source):
    spec=s.index_record(h.read_snapshot(binding(source),RUN,lambda sc,op:True),"fixture-v1")
    index=s.ChromaHistory("http://fixture.invalid")
    calls=[]
    def lookup(name):calls.append(name);return None
    monkeypatch.setattr(index,"_lookup_collection",lookup,raising=False)
    def forbid(*args):raise AssertionError("read created collection")
    monkeypatch.setattr(index,"_post",forbid)
    assert index.read(spec) is None
    assert calls==[spec["collection"]]
def test_malformed_index_response_holds(monkeypatch,source):
    spec=s.index_record(h.read_snapshot(binding(source),RUN,lambda sc,op:True),"fixture-v1")
    index=s.ChromaHistory("http://fixture.invalid")
    monkeypatch.setattr(index,"_lookup_collection",lambda n:"/existing",raising=False)
    monkeypatch.setattr(index,"_collection",lambda n:"/existing")
    monkeypatch.setattr(index,"_post",lambda *a:None)
    with pytest.raises(h.HistoryHold):index.read(spec)
