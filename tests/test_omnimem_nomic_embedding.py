import json,threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import pytest
from tools import omnimem_run_history as h
from tools import omnimem_nomic_embedding as n

DIGEST="a"*64;MODEL="nomic-embed-text:latest";VERSION="0.34.0"
@pytest.fixture
def endpoint():
    state={"version":VERSION,"digest":DIGEST,"models":[],"calls":[],"response":[1.0,0.0,0.0],"vram":0}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*a):pass
        def emit(self,obj,status=200):
            b=json.dumps(obj).encode();self.send_response(status);self.send_header("Content-Type","application/json");self.send_header("Content-Length",str(len(b)));self.end_headers();self.wfile.write(b)
        def do_GET(self):
            if self.path=="/api/version":return self.emit({"version":state["version"]})
            if self.path=="/api/tags":return self.emit({"models":[{"name":MODEL,"digest":state["digest"]}]})
            if self.path=="/api/ps":return self.emit({"models":state["models"]})
            return self.emit({},404)
        def do_POST(self):
            data=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["calls"].append((self.path,data))
            state["models"]=[{"name":MODEL,"digest":state["digest"],"size_vram":state["vram"]}]
            self.emit({"model":MODEL,"embeddings":[state["response"]],"prompt_eval_count":3})
    s=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    t=threading.Thread(target=s.serve_forever,daemon=True);t.start()
    yield f"http://127.0.0.1:{s.server_port}",state
    s.shutdown();s.server_close();t.join()

def client(endpoint):
    return n.NomicCPUEmbedding(endpoint[0],digest=DIGEST,version=VERSION,dimensions=3,num_thread=2)

def test_document_and_query_explicit_cpu_no_truncation(endpoint):
    c=client(endpoint);assert c("run history")==[1.0,0.0,0.0]
    assert c.query("find task")==[1.0,0.0,0.0]
    assert endpoint[1]["calls"]==[("/api/embed",{"model":MODEL,"input":"search_document: run history","truncate":False,
        "keep_alive":"2m","options":{"num_gpu":0,"num_thread":2}}),
       ("/api/embed",{"model":MODEL,"input":"search_query: find task","truncate":False,
        "keep_alive":"2m","options":{"num_gpu":0,"num_thread":2}})]
    assert c.fingerprint==client(endpoint).fingerprint

@pytest.mark.parametrize("bad",["digest","version","other_model","gpu","dimension","nan","zero","empty"])
def test_failed_checks_hold_without_fallback(endpoint,bad):
    url,s=endpoint;c=client(endpoint)
    if bad=="digest":s["digest"]="b"*64
    elif bad=="version":s["version"]="0.0.1"
    elif bad=="other_model":s["models"]=[{"name":"qwen","digest":"c"*64,"size_vram":0}]
    elif bad=="gpu":s["vram"]=100
    elif bad=="dimension":s["response"]=[1.0,0.0]
    elif bad=="nan":s["response"]=[float("nan"),0,1]
    elif bad=="zero":s["response"]=[0,0,0]
    with pytest.raises(h.HistoryHold):c("" if bad=="empty" else "one")
    assert len(s["calls"])==(0 if bad in ("digest","version","other_model","empty") else 1)

@pytest.mark.parametrize("url",["http://example.net:11435","https://127.0.0.1:11435","http://localhost:11435","http://127.0.0.1:11435/v1","http://x@127.0.0.1:11435"])
def test_no_external_destination(url):
    with pytest.raises(ValueError):n.NomicCPUEmbedding(url,digest=DIGEST,version=VERSION,dimensions=3,num_thread=2)
