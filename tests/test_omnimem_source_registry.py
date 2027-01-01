import base64
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest

from tools.omnimem_git_sync import ProjectSource, build_manifest


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ).stdout.decode().strip()


def init(repo, value):
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "src").mkdir()
    for name, text in [("same.py", value), ("remove.py", "remove"), ("rename.py", "rename"), (".env.py", "excluded")]:
        (repo / "src" / name).write_text(text, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "initial")


def entry(root, repo, project, source, namespace):
    return {
        "binding": {"project_id": project, "source_id": source, "namespace": namespace,
                    "policy_version": "v1", "chunk_version": "v1", "embedding_version": "v1"},
        "repo": str(repo), "trusted_root": str(root), "ref": "refs/heads/main",
        "prefixes": ["src"], "extensions": [".py"], "max_files": 20, "max_bytes": 100000,
        "read_profiles": ["reader", "owner"], "sync_profiles": ["owner"],
    }


@pytest.fixture
def lab(tmp_path):
    with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
        root = Path(directory)
        one, two = root / "one", root / "two"
        init(one, "one\n")
        init(two, "two\n")
        doc = {"schema": "omnimem.source-registry.v1", "revision": 1,
               "sources": [entry(root, one, "p1", "s1", "n1"),
                           entry(root, two, "p2", "s1", "n2"),
                           entry(root, two, "p1", "s2", "n3")]}
        yield root, one, two, doc
    assert not root.exists()


def api():
    from tools.omnimem_source_registry import SourceRegistry, GitSourceBridge
    return SourceRegistry, GitSourceBridge


def bridge(doc):
    registry, cls = api()
    return cls(registry.from_document(doc))


def initial(b):
    return b.prepare("owner", "p1", "s1")


def commit(repo):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "next")


def test_two_projects_and_multiple_sources(lab):
    _, _, _, doc = lab
    b = bridge(doc)
    a = initial(b)
    second = b.prepare("owner", "p2", "s1")
    third = b.prepare("owner", "p1", "s2")
    assert [r["binding"]["namespace"] for r in (a, second, third)] == ["n1", "n2", "n3"]
    same = lambda r: next(f for f in r["manifest"]["files"] if f["path"] == "src/same.py")
    assert same(a)["blob_sha"] != same(second)["blob_sha"]
    assert third["manifest"]["project_id"] == "p1"
    doc["sources"][0]["binding"]["namespace"] = "changed"
    assert initial(b)["binding"]["namespace"] == "n1"


def test_denial_before_git_and_read_only(lab, monkeypatch):
    _, _, _, doc = lab
    registry, bridge_type = api()
    r = registry.from_document(doc)
    b = bridge_type(r)
    import tools.omnimem_source_registry as module
    def forbidden(*args, **kwargs):
        pytest.fail("Git called before grant")
    monkeypatch.setattr(module, "build_manifest", forbidden)
    assert r.resolve("reader", "p1", "s1", "read") is not None
    for args in [("intruder", "p1", "s1"), ("reader", "p1", "s1"), ("owner", "missing", "s1")]:
        with pytest.raises(PermissionError):
            b.prepare(*args)
        with pytest.raises(PermissionError):
            b.read_blob(*args, {}, "src/same.py", "0" * 40)
    with pytest.raises(PermissionError):
        r.resolve("owner", "p1", "s1", "write")


def test_strict_registry_and_paths(lab):
    root, one, _, doc = lab
    registry, _ = api()
    for key, value in [("revision", True), ("schema", "wrong"), ("sources", [doc["sources"][0]] * 2)]:
        invalid = copy.deepcopy(doc)
        invalid[key] = value
        with pytest.raises(ValueError):
            registry.from_document(invalid)
    duplicate_namespace = copy.deepcopy(doc)
    duplicate_namespace["sources"][1]["binding"]["namespace"] = "n1"
    with pytest.raises(ValueError):
        registry.from_document(duplicate_namespace)
    for key, value in [("ref", "HEAD"), ("ref", "refs/heads/*"), ("ref", "refs/heads/../bad"),
                       ("repo", "relative"), ("repo", str(root) + "/one/../one"), ("max_files", 1001),
                       ("max_bytes", True), ("prefixes", ["../src"]), ("extensions", [".py", ".PY"]),
                       ("read_profiles", ["reader", "reader"]), ("unknown", "x")]:
        invalid = copy.deepcopy(doc)
        invalid["sources"][0][key] = value
        with pytest.raises(ValueError):
            registry.from_document(invalid)
    alias = root / "alias"
    alias.symlink_to(one)
    invalid = copy.deepcopy(doc)
    invalid["sources"][0]["repo"] = str(alias)
    with pytest.raises(ValueError):
        bridge(invalid).prepare("owner", "p1", "s1")


def test_dirty_and_unapproved_branch_ignored(lab):
    _, one, _, doc = lab
    b = bridge(doc)
    a = initial(b)
    git(one, "checkout", "-qb", "unapproved")
    (one / "src" / "same.py").write_text("different branch")
    commit(one)
    (one / "src" / "same.py").write_text("uncommitted")
    assert initial(b) == a
    assert git(one, "status", "--porcelain") == "M src/same.py"


def test_first_manifest_is_exact_a(lab):
    _, one, _, doc = lab
    result = initial(bridge(doc))
    source = ProjectSource("p1", "s1", "n1", str(one), doc["sources"][0]["trusted_root"],
                           "refs/heads/main", ("src",), (".py",), 20, 100000)
    assert result == {"binding": doc["sources"][0]["binding"], "manifest": build_manifest(source), "delta": None}


def test_increment_and_rename(lab):
    _, one, _, doc = lab
    b = bridge(doc)
    old = initial(b)["manifest"]
    (one / "src" / "same.py").write_text("edit")
    (one / "src" / "remove.py").unlink()
    (one / "src" / "rename.py").rename(one / "src" / "renamed.py")
    (one / "src" / "new.py").write_text("new")
    commit(one)
    nxt = b.prepare("owner", "p1", "s1", old)
    assert nxt["delta"] == {"added": ["src/new.py", "src/renamed.py"],
                            "changed": ["src/same.py"], "deleted": ["src/remove.py", "src/rename.py"]}
    assert nxt["manifest"]["commit"] == git(one, "rev-parse", "refs/heads/main")


def test_unchanged_and_forged_prior(lab):
    _, _, _, doc = lab
    b = bridge(doc)
    old = initial(b)["manifest"]
    assert b.prepare("owner", "p1", "s1", old)["delta"] is None
    forged = copy.deepcopy(old)
    forged["files"][0]["size"] = True
    with pytest.raises(ValueError):
        b.prepare("owner", "p1", "s1", forged)


def test_pinned_blob_and_forged_provenance(lab):
    _, one, _, doc = lab
    b = bridge(doc)
    a = initial(b)["manifest"]
    item = next(f for f in a["files"] if f["path"] == "src/same.py")
    (one / "src" / "same.py").write_text("dirty override")
    assert b.read_blob("owner", "p1", "s1", a, item["path"], item["blob_sha"]) == b"one\n"
    commit(one)
    assert b.read_blob("owner", "p1", "s1", a, item["path"], item["blob_sha"]) == b"one\n"
    for manifest, path, sha in [(a, "../x", item["blob_sha"]), (a, item["path"], "0"*40),
                                (dict(a, namespace="n2"), item["path"], item["blob_sha"]),
                                (a, "src/.env.py", item["blob_sha"])]:
        with pytest.raises(ValueError):
            b.read_blob("owner", "p1", "s1", manifest, path, sha)


def test_unrelated_or_missing_ref_hold(lab):
    _, one, _, doc = lab
    b = bridge(doc)
    a = initial(b)["manifest"]
    item = a["files"][0]
    git(one, "checkout", "--orphan", "new-history")
    git(one, "rm", "-rf", ".")
    (one / "src").mkdir(exist_ok=True)
    (one / "src" / "new.py").write_text("new history")
    commit(one)
    git(one, "branch", "-f", "main", "HEAD")
    with pytest.raises((ValueError, RuntimeError)):
        b.prepare("owner", "p1", "s1", a)
    with pytest.raises((ValueError, RuntimeError)):
        b.read_blob("owner", "p1", "s1", a, item["path"], item["blob_sha"])
    git(one, "branch", "-D", "main")
    with pytest.raises((ValueError, RuntimeError)):
        initial(b)


def test_limits_order_and_private_cli(lab):
    root, one, _, doc = lab
    config = root / "registry.json"
    config.write_text(json.dumps(doc))
    def cli(request):
        return subprocess.run([sys.executable, "-m", "tools.omnimem_source_registry", str(config)],
                              input=json.dumps(request).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    req = {"op": "prepare", "profile_id": "owner", "project_id": "p1", "source_id": "s1", "prior_manifest": None}
    response = cli(req)
    assert response.returncode == 0 and not response.stderr
    a = json.loads(response.stdout)["manifest"]
    item = next(f for f in a["files"] if f["path"] == "src/same.py")
    r = cli({"op":"read_blob", "profile_id":"owner", "project_id":"p1", "source_id":"s1",
             "manifest":a, "path":item["path"], "blob_sha":item["blob_sha"]})
    assert r.returncode == 0 and base64.b64decode(json.loads(r.stdout)["blob_base64"]) == b"one\n"
    r = cli(dict(req, repo=str(one)))
    assert r.returncode != 0 and json.loads(r.stdout) == {"error":"INVALID"}
    assert str(one).encode() not in r.stdout + r.stderr
    for key, value in [("max_files", 1), ("max_bytes", 1)]:
        invalid = copy.deepcopy(doc)
        invalid["sources"][0][key] = value
        with pytest.raises((ValueError, RuntimeError)):
            initial(bridge(invalid))
    bigger = copy.deepcopy(doc)
    bigger["sources"][0]["max_bytes"] = 2*1024*1024
    (one / "src" / "large.py").write_text("x"*(1024*1024+1))
    commit(one)
    with pytest.raises(ValueError):
        initial(bridge(bigger))
    (one / "src" / "large.py").unlink()
    (one / "src" / "𐀀.py").write_text("astral")
    (one / "src" / "\ue000.py").write_text("bmp")
    commit(one)
    with pytest.raises(ValueError):
        initial(bridge(doc))
