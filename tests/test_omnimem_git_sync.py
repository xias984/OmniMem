import shutil
import subprocess
from dataclasses import replace

import pytest

from tools.omnimem_git_sync import ProjectSource, build_manifest, compute_delta


@pytest.fixture
def repositories(tmp_path):
    if shutil.which("git") is None:
        pytest.fail("Git is required to qualify the local Git adapter")

    def git(repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.decode().strip()

    repos = []
    for name in ("one", "two"):
        repo = tmp_path / name
        repo.mkdir()
        git(repo, "init", "-q")
        git(repo, "config", "user.name", "Fixture")
        git(repo, "config", "user.email", "fixture@example.invalid")
        (repo / "src").mkdir()
        (repo / "src" / "same.py").write_text("original\n", encoding="utf-8")
        (repo / "src" / "remove.py").write_text("remove\n", encoding="utf-8")
        (repo / "src" / "rename.py").write_text("rename\n", encoding="utf-8")
        (repo / "src" / ".env.py").write_text("private\n", encoding="utf-8")
        (repo / "src" / "binary.py").write_bytes(b"binary\x00data")
        (repo / "src" / "link.py").symlink_to("same.py")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "initial")
        repos.append(repo)
    return tmp_path, repos, git


def source(root, repo, project="project"):
    return ProjectSource(project_id=project, source_id="source", namespace="team", repo=str(repo), trusted_root=str(root), ref="HEAD", prefixes=("src",), extensions=(".py",), max_files=20, max_bytes=10000)


def test_manifest_delta_and_scope(repositories):
    root, (repo, other), git = repositories
    spec = source(root, repo)
    initial = build_manifest(spec)
    assert initial == build_manifest(spec)
    assert [entry["path"] for entry in initial["files"]] == ["src/remove.py", "src/rename.py", "src/same.py"]
    assert all(set(entry) == {"path", "blob_sha", "size"} for entry in initial["files"])
    assert compute_delta(spec, initial, initial) == {"added": [], "changed": [], "deleted": []}
    (repo / "src" / "same.py").write_text("dirty\n", encoding="utf-8")
    assert build_manifest(spec) == initial
    (repo / "src" / "remove.py").unlink()
    (repo / "src" / "rename.py").rename(repo / "src" / "renamed.py")
    (repo / "src" / "new.py").write_text("new\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "change")
    current = build_manifest(spec)
    assert compute_delta(spec, initial, current) == {"added": ["src/new.py", "src/renamed.py"], "changed": ["src/same.py"], "deleted": ["src/remove.py", "src/rename.py"]}
    other_manifest = build_manifest(source(root, other, "other-project"))
    with pytest.raises((ValueError, RuntimeError)):
        compute_delta(spec, other_manifest, current)
    forged = dict(initial, namespace="other")
    with pytest.raises((ValueError, RuntimeError)):
        compute_delta(spec, forged, current)
    with pytest.raises((ValueError, RuntimeError)):
        build_manifest(replace(spec, ref="missing-ref"))
    with pytest.raises((ValueError, RuntimeError)):
        build_manifest(replace(spec, max_files=1))
    with pytest.raises((ValueError, RuntimeError)):
        build_manifest(replace(spec, max_bytes=1))
    with pytest.raises((ValueError, RuntimeError)):
        build_manifest(replace(spec, trusted_root=str(other)))


def test_non_ancestor_and_submodule(repositories):
    root, (repo, other), git = repositories
    spec = source(root, repo)
    initial = build_manifest(spec)
    git(repo, "checkout", "--orphan", "unrelated")
    git(repo, "rm", "-rf", ".")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "fresh.py").write_text("fresh\n", encoding="utf-8")
    # Install a gitlink directly in the fixture index; the adapter only reads commits.
    other_commit = git(other, "rev-parse", "HEAD")
    git(repo, "update-index", "--add", "--cacheinfo", "160000," + other_commit + ",src/nested.py")
    git(repo, "add", "src/fresh.py")
    git(repo, "commit", "-qm", "unrelated")
    current = build_manifest(spec)
    assert [entry["path"] for entry in current["files"]] == ["src/fresh.py"]
    with pytest.raises((ValueError, RuntimeError), match="full rebuild"):
        compute_delta(spec, initial, current)


def test_rejects_non_nul_binary_and_non_text_controls(repositories):
    root, (repo, _), git = repositories
    (repo / "src" / "binary-no-nul.py").write_bytes(b"\xff\xfe\x01\x02")
    (repo / "src" / "control.py").write_bytes(b"data\x01\x7f")
    (repo / "src" / "unicode.py").write_text("# café\n\tvalore = 42\r\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "binary and text fixtures")
    before = git(repo, "status", "--porcelain")
    manifest = build_manifest(source(root, repo))
    paths = {entry["path"] for entry in manifest["files"]}
    assert "src/binary-no-nul.py" not in paths
    assert "src/control.py" not in paths
    assert "src/unicode.py" in paths
    assert all(set(entry) == {"path", "blob_sha", "size"} for entry in manifest["files"])
    assert git(repo, "status", "--porcelain") == before


def test_rejects_credential_like_names_regardless_of_extension(repositories):
    root, (repo, _), git = repositories
    names = ("CrEdEnTiAlS.py", "credential.json", "auth.json", ".npmrc", ".pypirc", ".netrc", ".git-credentials")
    for name in names:
        (repo / "src" / name).write_text("synthetic fixture only\n", encoding="utf-8")
    (repo / "src" / "ordinary.json").write_text('{"value": 42}', encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "credential path fixtures")
    spec = replace(source(root, repo), extensions=(".py", ".json", ".npmrc", ".pypirc", ".netrc", ".git-credentials"))
    before = git(repo, "status", "--porcelain")
    paths = {entry["path"] for entry in build_manifest(spec)["files"]}
    assert not ({f"src/{name}" for name in names} & paths)
    assert "src/ordinary.json" in paths
    assert "src/same.py" in paths
    assert git(repo, "status", "--porcelain") == before
