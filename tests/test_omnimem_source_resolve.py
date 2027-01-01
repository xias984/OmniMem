import json
import subprocess
import sys
from test_omnimem_source_registry import lab, api

def test_binding_only_read_unavailable_repo(lab):
    root, one, _, doc = lab
    path = root / "registry.json"
    path.write_text(json.dumps(doc))
    one.rename(root / "offline")
    def resolve(profile, operation, **extra):
        request = dict(op="resolve", profile_id=profile, project_id="p1",
                       source_id="s1", operation=operation, **extra)
        result = subprocess.run([sys.executable, "-m", "tools.omnimem_source_registry", str(path)],
                                input=json.dumps(request).encode(), capture_output=True, timeout=10)
        assert not result.stderr
        return json.loads(result.stdout)
    assert resolve("reader", "read") == doc["sources"][0]["binding"]
    assert resolve("reader", "sync") == {"error": "DENIED"}
    assert resolve("intruder", "read") == {"error": "DENIED"}
    assert resolve("owner", "write") == {"error": "DENIED"}
    assert resolve("owner", "read", repo=str(one)) == {"error": "INVALID"}
    doc["sources"][0]["read_profiles"] = []
    path.write_text(json.dumps(doc))
    assert resolve("reader", "read") == {"error": "DENIED"}
