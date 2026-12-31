"""Bounded, read-only manifests for explicitly approved local Git sources."""

from dataclasses import dataclass, replace
import os
from pathlib import Path
import re
import selectors
import subprocess
import time


_HEX = re.compile(r"[0-9a-f]{40}\Z")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,255}\Z")
_EXTENSION = re.compile(r"\.[a-z0-9][a-z0-9._-]{0,31}\Z")
_DENIED_COMPONENTS = {".git", ".env", ".ssh", ".aws", ".gnupg", "credentials", "secrets", "secret"}
_DENIED_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".jks", ".keystore"}
_MAX_TREE_OUTPUT = 16 * 1024 * 1024
_TIMEOUT = 15.0


@dataclass(frozen=True)
class ProjectSource:
    project_id: str
    source_id: str
    namespace: str
    repo: str
    trusted_root: str
    ref: str
    prefixes: tuple
    extensions: tuple
    max_files: int
    max_bytes: int


def _path(value):
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise ValueError("invalid relative path")
    parts = value.split("/")
    if any(part in ("", ".", "..") or any(ord(c) < 32 or ord(c) == 127 for c in part) for part in parts):
        raise ValueError("invalid relative path")
    return value


def _validate(source):
    if not isinstance(source, ProjectSource):
        raise ValueError("invalid source")
    for value in (source.project_id, source.source_id, source.namespace):
        if not isinstance(value, str) or not _ID.fullmatch(value):
            raise ValueError("invalid identity")
    if not isinstance(source.ref, str) or not _REF.fullmatch(source.ref) or ".." in source.ref or "//" in source.ref or source.ref.endswith(("/", ".", ".lock")):
        raise ValueError("invalid ref")
    if not isinstance(source.repo, str) or not isinstance(source.trusted_root, str) or not os.path.isabs(source.repo) or not os.path.isabs(source.trusted_root):
        raise ValueError("repository and trusted root must be absolute")
    root = os.path.realpath(source.trusted_root)
    repo = os.path.realpath(source.repo)
    if not os.path.isdir(root) or not os.path.isdir(repo) or os.path.commonpath((root, repo)) != root:
        raise ValueError("repository outside trusted root")
    for value in (source.max_files, source.max_bytes):
        if type(value) is not int or value <= 0:
            raise ValueError("limits must be positive integers")
    if not isinstance(source.prefixes, (tuple, list)) or not source.prefixes or not isinstance(source.extensions, (tuple, list)) or not source.extensions:
        raise ValueError("allowlists must be nonempty")
    prefixes = tuple(_path(p).lower() for p in source.prefixes)
    if any(not isinstance(e, str) or not _EXTENSION.fullmatch(e.lower()) for e in source.extensions):
        raise ValueError("invalid extension")
    extensions = tuple(e.lower() for e in source.extensions)
    return repo, prefixes, extensions


def _git(repo, args, limit):
    env = {
        "PATH": os.defpath,
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    command = ["git", "--no-optional-locks", "-C", repo, "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false", *args]
    try:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    except OSError as exc:
        raise RuntimeError("could not start Git") from exc
    output = bytearray()
    error = bytearray()
    deadline = time.monotonic() + _TIMEOUT
    selector = selectors.DefaultSelector()
    try:
        selector.register(proc.stdout, selectors.EVENT_READ, output)
        selector.register(proc.stderr, selectors.EVENT_READ, error)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Git timed out")
            events = selector.select(remaining)
            if not events:
                raise RuntimeError("Git timed out")
            for key, _ in events:
                chunk = os.read(key.fileobj.fileno(), 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                target = key.data
                target.extend(chunk)
                if len(target) > (limit if target is output else 65536):
                    raise RuntimeError("Git output limit exceeded")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("Git timed out")
        try:
            code = proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Git timed out") from exc
        if code:
            raise RuntimeError("Git command failed")
        return bytes(output)
    finally:
        selector.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        proc.stdout.close()
        proc.stderr.close()


def _line(data):
    try:
        value = data.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("unexpected Git output") from exc
    if not value.endswith("\n") or "\n" in value[:-1]:
        raise ValueError("unexpected Git output")
    return value[:-1]


def _sha(value):
    if not isinstance(value, str) or not _HEX.fullmatch(value):
        raise ValueError("invalid Git object ID")
    return value


def _denied(path):
    parts = path.casefold().split("/")
    name = parts[-1]
    return (any(p in _DENIED_COMPONENTS or p.startswith(".env.") for p in parts)
            or name in {"id_rsa", "id_ed25519", ".npmrc", ".pypirc", ".netrc",
                        ".git-credentials", "auth.json", "auth.yml", "auth.yaml", "auth.toml"}
            or any(name.endswith(suffix) for suffix in _DENIED_SUFFIXES)
            or any(word in name for word in ("secret", "password", "token", "credential")))


def _is_text_blob(data):
    """Admit strict UTF-8 text with ordinary line whitespace only.

    This is an encoding/path policy, not a detector of every embedded secret.
    """
    if any((value < 32 and value not in (9, 10, 13)) or value == 127 for value in data):
        return False
    try:
        data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return False
    return True


def build_manifest(source):
    repo, prefixes, extensions = _validate(source)
    top = _line(_git(repo, ["rev-parse", "--show-toplevel"], 4096))
    if os.path.realpath(top) != repo:
        raise ValueError("repository must be its own worktree root")
    commit = _sha(_line(_git(repo, ["rev-parse", "--verify", "--end-of-options", source.ref + "^{commit}"], 128)))
    tree = _sha(_line(_git(repo, ["rev-parse", "--verify", "--end-of-options", commit + "^{tree}"], 128)))
    raw = _git(repo, ["ls-tree", "-r", "-z", "-l", "--full-tree", commit], _MAX_TREE_OUTPUT)
    if raw and not raw.endswith(b"\0"):
        raise ValueError("unterminated Git tree")
    files = []
    total = 0
    seen = set()
    for record in raw.split(b"\0")[:-1]:
        try:
            header, raw_path = record.split(b"\t", 1)
            mode, kind, oid, size_text = header.split()
            path = _path(raw_path.decode("utf-8"))
            oid = _sha(oid.decode("ascii"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("invalid Git tree entry") from exc
        if path in seen:
            raise ValueError("duplicate Git tree path")
        seen.add(path)
        if mode == b"160000" and kind == b"commit" and size_text == b"-":
            continue
        if mode == b"120000" and kind == b"blob":
            if not size_text.isdigit():
                raise ValueError("invalid blob size")
            continue
        if mode not in (b"100644", b"100755") or kind != b"blob" or not size_text.isdigit():
            raise ValueError("unexpected Git tree entry")
        size = int(size_text)
        lower = path.lower()
        if _denied(path) or not any(lower == p or lower.startswith(p + "/") for p in prefixes) or not any(lower.endswith(e) for e in extensions):
            continue
        # Count all eligible blobs before binary filtering, to bound inspection work.
        total += size
        if len(files) >= source.max_files or total > source.max_bytes:
            raise ValueError("source limits exceeded")
        data = _git(repo, ["cat-file", "blob", oid], size)
        if len(data) != size:
            raise ValueError("blob size mismatch")
        if not _is_text_blob(data):
            # Rejected non-text blobs still consume the file-count budget.
            files.append(None)
            continue
        files.append({"path": path, "blob_sha": oid, "size": size})
    entries = sorted((entry for entry in files if entry is not None), key=lambda entry: entry["path"])
    return {"project_id": source.project_id, "source_id": source.source_id, "namespace": source.namespace, "commit": commit, "tree": tree, "files": entries}


def compute_delta(source, prior, current):
    repo, _, _ = _validate(source)
    if not isinstance(prior, dict) or not isinstance(current, dict):
        raise ValueError("invalid manifest")
    # Reconstruct both manifests from Git so callers cannot forge their contents or scope.
    for manifest in (prior, current):
        commit = _sha(manifest.get("commit"))
        expected = build_manifest(replace(source, ref=commit))
        if manifest != expected:
            raise ValueError("manifest does not match source and commit")
    if current != build_manifest(source):
        raise ValueError("current manifest does not match source ref")
    if prior["commit"] != current["commit"]:
        try:
            _git(repo, ["merge-base", "--is-ancestor", prior["commit"], current["commit"]], 0)
        except RuntimeError as exc:
            raise ValueError("full rebuild required: prior commit is not an ancestor or ancestry could not be verified") from exc
    old = {entry["path"]: entry for entry in prior["files"]}
    new = {entry["path"]: entry for entry in current["files"]}
    return {
        "added": sorted(new.keys() - old.keys()),
        "changed": sorted(path for path in old.keys() & new.keys() if old[path] != new[path]),
        "deleted": sorted(old.keys() - new.keys()),
    }
