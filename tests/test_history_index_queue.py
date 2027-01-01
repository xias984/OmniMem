import pytest
from tools import omnimem_run_history as h, omnimem_history_sync as s
from test_omnimem_run_history import source,binding,RUN
from test_exact_history_index import Ledger,Index,no_embed

def test_job_identity_exact_archive_scope_and_embedding(source):
    snap=h.read_snapshot(binding(source),RUN,lambda *_:True)
    scope=binding(source).scope
    from tools.omnimem_history_queue import job_for
    job=job_for(snap,"fixture-v1",scope)
    assert job.index_id==s.index_record(snap,"fixture-v1")["id"]
    assert job_for(snap,"fixture-v2",scope).index_id!=job.index_id
    with pytest.raises(h.HistoryDenied):job_for(snap,"fixture-v1",h.Scope("other",scope.project_id,scope.source_id,scope.repo_id))

def test_job_reloads_exact_archived_revision_and_authorizes(source):
    from tools.omnimem_history_queue import job_for,perform
    snap=h.read_snapshot(binding(source),RUN,lambda *_:True)
    scope=binding(source).scope;job=job_for(snap,"fixture-v1",scope);index=Index();ledger=Ledger()
    with pytest.raises(h.HistoryHold):perform(job,lambda *_:{**snap,"sha256":"0"*64},index,ledger,no_embed,lambda *_:True)
    with pytest.raises(h.HistoryDenied):perform(job,lambda *_:snap,index,ledger,no_embed,lambda *_:False)
    perform(job,lambda *_:snap,index,ledger,lambda _:[.1,.2],lambda *_:True)
    index.data.clear()
    perform(job,lambda *_:snap,index,ledger,no_embed,lambda *_:True)
    assert index.read(s.index_record(snap,"fixture-v1"))==s._vector([.1,.2])
