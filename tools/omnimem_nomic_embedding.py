"""Private, explicitly bound local CPU embedding for Nova run history.

No provider selection, download, external HTTP, redirects, truncation or
fallback. A dedicated Ollama host must already own the locally pinned model.
"""
import json,math,re,urllib.parse,urllib.request
from tools import omnimem_run_history as h,omnimem_history_sync as s

MODEL="nomic-embed-text:latest"
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None
def need(ok):
    if not ok:raise h.HistoryHold("local embedding not verified")

class NomicCPUEmbedding:
    def __init__(self,base,*,digest,version,dimensions=768,num_thread=2):
        p=urllib.parse.urlsplit(base)
        try:
            valid=(p.scheme=="http" and p.hostname=="127.0.0.1" and p.port is not None
                   and 0<p.port<=65535 and p.netloc==f"127.0.0.1:{p.port}"
                   and p.path in ("","/") and not p.query and not p.fragment)
        except ValueError:valid=False
        if not (valid and isinstance(digest,str) and re.fullmatch(r"[a-f0-9]{64}",digest)
                and isinstance(version,str) and re.fullmatch(r"[0-9A-Za-z._-]{1,40}",version)
                and type(dimensions) is int and 1<=dimensions<=4096
                and type(num_thread) is int and 1<=num_thread<=8):
            raise ValueError("unbound local embedding configuration")
        self.base=base.rstrip("/");self.digest=digest;self.version=version
        self.dimensions=dimensions;self.num_thread=num_thread
        self.fingerprint="nomic-cpu-v1-"+h.digest_record({"model":MODEL,"digest":digest,"runtime":version,
            "dimensions":dimensions,"num_thread":num_thread,"api":"embed-v1","prefix":"search_document/search_query",
            "backend":"cpu","truncate":False})
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    def _request(self,path,body=None):
        need(path in ("/api/version","/api/tags","/api/ps","/api/embed"))
        try:
            data=None if body is None else json.dumps(body,ensure_ascii=False,allow_nan=False).encode()
            req=urllib.request.Request(self.base+path,data=data,headers={"Content-Type":"application/json"})
            with self.opener.open(req,timeout=90 if body is not None else 8) as response:
                raw=response.read(524289);need(len(raw)<=524288)
                result=json.loads(raw);need(isinstance(result,dict))
                return result
        except (OSError,ValueError,TypeError,UnicodeError):
            raise h.HistoryHold("local embedding endpoint unavailable") from None
    def _identity(self):
        version=self._request("/api/version");need(version.get("version")==self.version)
        models=self._request("/api/tags").get("models")
        need(isinstance(models,list) and all(isinstance(m,dict) for m in models))
        # Dedicated store, exactly one pinned model; never dispatch to a shared host.
        need(len(models)==1 and models[0].get("name")==MODEL
             and str(models[0].get("digest","")).removeprefix("sha256:")==self.digest)
    def _cpu(self,required):
        models=self._request("/api/ps").get("models")
        need(isinstance(models,list) and len(models)<=1)
        if not models:need(not required);return
        m=models[0];need(isinstance(m,dict) and m.get("name")==MODEL
             and str(m.get("digest","")).removeprefix("sha256:")==self.digest
             and type(m.get("size_vram")) is int and m["size_vram"]==0)
    def _embed(self,text,prefix):
        need(isinstance(text,str) and bool(text.strip()) and len(text.encode("utf-8"))<=32768)
        self._identity();self._cpu(False)
        result=self._request("/api/embed",{"model":MODEL,"input":prefix+text,
            "truncate":False,"keep_alive":"2m","options":{"num_gpu":0,"num_thread":self.num_thread}})
        need(result.get("model")==MODEL and isinstance(result.get("embeddings"),list)
             and len(result["embeddings"])==1)
        v=s._vector(result["embeddings"][0]);need(len(v)==self.dimensions)
        norm=math.sqrt(sum(x*x for x in v));need(0.98<=norm<=1.02)
        self._cpu(True);self._identity()
        return v
    def __call__(self,text):return self._embed(text,"search_document: ")
    def query(self,text):return self._embed(text,"search_query: ")
