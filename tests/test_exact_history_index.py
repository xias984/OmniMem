import pytest
from tools import omnimem_run_history as h, omnimem_history_sync as s
from test_omnimem_run_history import source,binding,RUN

class Ledger:
    def __init__(self): self.receipts={};self.payloads={}
    def get(self,i): return self.receipts.get(i)
    def save(self,i,r): self.receipts.setdefault(i,r);assert self.receipts[i]==r
    def load_vector(self,i): return self.payloads.get(i)
    def save_vector(self,i,v):
        self.payloads.setdefault(i,v)
        if self.payloads[i]!=v: raise h.HistoryHold("vector conflict")
        return self.payloads[i]
class Index:
    def __init__(self): self.data={}; self.fail=False
    def read(self,spec): return self.data.get(spec["id"])
    def put(self,spec,v):
        if self.fail: raise h.HistoryHold("offline")
        self.data[spec["id"]]=v

def spec_for(source):
    return s.index_record(h.read_snapshot(binding(source),RUN,lambda *_:True),"fixture-v1")
def no_embed(_): raise AssertionError("unexpected embedding")

def test_rebuild_uses_exact_persisted_vector(source):
    spec=spec_for(source); ledger=Ledger(); idx=Index()
    expected=s._vector([.123456789,-.23456789,.3456789])
    s.ensure_index(spec,idx,ledger,lambda _:expected,lambda:None)
    idx.data.clear()
    s.ensure_index(spec,idx,ledger,no_embed,lambda:None)
    assert idx.read(spec)==expected
    assert s.verify_index(spec,idx,ledger)==expected

def test_outage_after_payload_does_not_repeat_embedding(source):
    spec=spec_for(source);ledger=Ledger();idx=Index();idx.fail=True
    with pytest.raises(h.HistoryHold):s.ensure_index(spec,idx,ledger,lambda _:[.1,.2],lambda:None)
    assert ledger.load_vector(spec["id"])==s._vector([.1,.2])
    idx.fail=False
    s.ensure_index(spec,idx,ledger,no_embed,lambda:None)
    assert s.verify_index(spec,idx,ledger)==s._vector([.1,.2])

def test_legacy_migration_requires_existing_attested_vector(source):
    spec=spec_for(source);ledger=Ledger();idx=Index();v=s._vector([.2,.3])
    ledger.save(spec["id"],s.index_receipt(spec,v))
    with pytest.raises(h.HistoryHold):s.ensure_index(spec,idx,ledger,no_embed,lambda:None)
    idx.put(spec,v)
    s.ensure_index(spec,idx,ledger,no_embed,lambda:None)
    assert ledger.load_vector(spec["id"])==v
    idx.put(spec,s._vector([.3,.4]))
    with pytest.raises(h.HistoryHold):s.ensure_index(spec,idx,ledger,no_embed,lambda:None)

def test_vector_payload_roundtrip_exact_and_corruption():
    v=s._vector([.1,-.2,1.0]);raw,sha=s.vector_payload(v)
    assert s.decode_vector(raw,sha)==v
    with pytest.raises(h.HistoryHold):s.decode_vector(raw[:-1]+bytes([raw[-1]^1]),sha)
    with pytest.raises(h.HistoryHold):s.decode_vector(b'123',sha)

def test_revocation_prevents_chroma_write(source):
    spec=spec_for(source);ledger=Ledger();idx=Index();calls=0
    def allow():
        nonlocal calls
        calls+=1
        if calls>=2:raise h.HistoryDenied("revoked")
    with pytest.raises(h.HistoryDenied):s.ensure_index(spec,idx,ledger,lambda _:[.1,.2],allow)
    assert idx.read(spec) is None
