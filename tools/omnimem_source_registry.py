"""Private, read-only bridge from an approved source registry to Git objects.

The registry and principal come from a trusted host process. This module is
not an HTTP authentication boundary and must not be exposed directly.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, replace
import hashlib
import json
import os
import re
import sys
from types import MappingProxyType

from tools.omnimem_git_sync import (
    ProjectSource, _git, _is_text_blob, _path, _validate, build_manifest, compute_delta,
)

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_REF = re.compile(r"refs/heads/[A-Za-z0-9][A-Za-z0-9._/-]{0,244}\Z")
_EXT = re.compile(r"\.[a-z0-9][a-z0-9._-]{0,31}\Z")
_BINDING = ("project_id", "source_id", "namespace", "policy_version", "chunk_version", "embedding_version")
_SOURCE = {"binding", "repo", "trusted_root", "ref", "prefixes", "extensions",
           "max_files", "max_bytes", "read_profiles", "sync_profiles"}
_MANIFEST = {"project_id", "source_id", "namespace", "commit", "tree", "files"}
_MAX_FILES = 1000
_MAX_BYTES = 8 * 1024 * 1024
_MAX_BLOB = 1024 * 1024
_MAX_JSON = 16 * 1024 * 1024


class HoldError(ValueError):
    """The approved source could not be reconciled without a new decision."""


def _exact(value, keys):
    if type(value) is not dict or set(value) != set(keys):
        raise ValueError("Invalid object shape")


def _identity(value):
    return type(value) is str and _ID.fullmatch(value) is not None


def _sha(value):
    return type(value) is str and _SHA.fullmatch(value) is not None


def _absolute(value):
    if (type(value) is not str or not os.path.isabs(value)
            or value != os.path.normpath(value) or value.startswith("//")
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError("Invalid approved directory")
    return value


def _ref(value):
    if (type(value) is not str or not _REF.fullmatch(value) or ".." in value or "//" in value
            or any(part.startswith(".") or part.endswith(".lock") or part.endswith(".")
                   for part in value.split("/")) or value.endswith("/")):
        raise ValueError("Invalid approved branch")
    return value


def _bounded_int(value, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError("Invalid source limit")
    return value


def _tuple(value, validator, maximum, *, nonempty=False, fold=False):
    if type(value) is not list or len(value) > maximum or (nonempty and not value):
        raise ValueError("Invalid list")
    result = []
    for element in value:
        if not validator(element):
            raise ValueError("Invalid list item")
        result.append(element)
    keys = [element.lower() for element in result] if fold else result
    if len(set(keys)) != len(keys):
        raise ValueError("Duplicate list item")
    return tuple(result)


def _prefix(value):
    return type(value) is str and len(value) <= 4096 and _path(value) == value


def _extension(value):
    return type(value) is str and _EXT.fullmatch(value.lower()) is not None


@dataclass(frozen=True)
class SourceRecord:
    source: ProjectSource
    binding_values: tuple[str, ...]
    read_profiles: tuple[str, ...]
    sync_profiles: tuple[str, ...]

    @property
    def binding(self):
        return dict(zip(_BINDING, self.binding_values))


@dataclass(frozen=True)
class SourceRegistry:
    revision: int
    _records: MappingProxyType

    @classmethod
    def from_document(cls, document):
        _exact(document, {"schema", "revision", "sources"})
        if document["schema"] != "omnimem.source-registry.v1":
            raise ValueError("Invalid registry schema")
        revision = document["revision"]
        if type(revision) is not int or revision <= 0:
            raise ValueError("Invalid revision")
        entries = document["sources"]
        if type(entries) is not list or len(entries) > 128:
            raise ValueError("Invalid sources")
        records = {}
        namespaces = set()
        for item in entries:
            _exact(item, _SOURCE)
            binding = item["binding"]
            _exact(binding, _BINDING)
            if not all(_identity(binding[k]) for k in _BINDING):
                raise ValueError("Invalid binding")
            key = (binding["project_id"], binding["source_id"])
            namespace = binding["namespace"]
            if key in records or namespace in namespaces:
                raise ValueError("Conflicting source or namespace")
            source = ProjectSource(
                project_id=key[0], source_id=key[1], namespace=namespace,
                repo=_absolute(item["repo"]), trusted_root=_absolute(item["trusted_root"]),
                ref=_ref(item["ref"]),
                prefixes=_tuple(item["prefixes"], _prefix, 128, nonempty=True, fold=True),
                extensions=_tuple(item["extensions"], _extension, 128, nonempty=True, fold=True),
                max_files=_bounded_int(item["max_files"], _MAX_FILES),
                max_bytes=_bounded_int(item["max_bytes"], _MAX_BYTES),
            )
            if os.path.commonpath((source.repo, source.trusted_root)) != source.trusted_root:
                raise ValueError("Repository outside approved root")
            records[key] = SourceRecord(
                source, tuple(binding[k] for k in _BINDING),
                _tuple(item["read_profiles"], _identity, 128),
                _tuple(item["sync_profiles"], _identity, 128),
            )
            namespaces.add(namespace)
        return cls(revision, MappingProxyType(records))

    def _grant(self, profile_id, project_id, source_id, operation):
        # Deny unknown and unauthorized identities before filesystem access.
        if (operation not in ("read", "sync") or not all(
                _identity(value) for value in (profile_id, project_id, source_id))):
            raise PermissionError("Source access denied")
        record = self._records.get((project_id, source_id))
        if record is None or profile_id not in (
                record.read_profiles if operation == "read" else record.sync_profiles):
            raise PermissionError("Source access denied")
        return record

    def resolve_binding(self, profile_id, project_id, source_id, operation):
        """Grant-only read of exact binding, even when the approved repo is offline."""
        return self._grant(profile_id, project_id, source_id, operation).binding

    def resolve(self, profile_id, project_id, source_id, operation):
        record = self._grant(profile_id, project_id, source_id, operation)
        source = record.source
        for directory in (source.repo, source.trusted_root):
            # Reject symlinks or aliases anywhere in the approved path.
            if os.path.realpath(directory) != directory:
                raise ValueError("Approved directory is an alias")
            if not os.path.isdir(directory):
                raise HoldError("Approved directory unavailable")
        _validate(source)
        return record


def _manifest(record, value):
    _exact(value, _MANIFEST)
    binding = record.binding
    for key in ("project_id", "source_id", "namespace"):
        if value[key] != binding[key]:
            raise ValueError("Manifest scope mismatch")
    if not (_sha(value["commit"]) and _sha(value["tree"])):
        raise ValueError("Invalid manifest object IDs")
    files = value["files"]
    if type(files) is not list or len(files) > record.source.max_files:
        raise ValueError("Invalid manifest files")
    paths = []
    total = 0
    for item in files:
        _exact(item, {"path", "blob_sha", "size"})
        path = item["path"]
        if (not _prefix(path) or not _sha(item["blob_sha"])
                or type(item["size"]) is not int or not 0 <= item["size"] <= _MAX_BLOB
                or any(0x7f <= ord(c) <= 0x9f or 0xd800 <= ord(c) <= 0xdfff for c in path)
                or len(path.encode("utf-16-be")) > 8192):
            raise ValueError("Invalid or unsupported manifest entry")
        total += item["size"]
        paths.append(path)
    if (total > record.source.max_bytes or len(set(paths)) != len(paths)
            or paths != sorted(paths, key=lambda p: p.encode("utf-16-be"))):
        raise ValueError("Manifest exceeds limits or has unsupported ordering")
    return value


def _build(record, source=None):
    try:
        value = build_manifest(source or record.source)
    except (ValueError, RuntimeError, OSError) as exc:
        raise HoldError("Approved Git source unavailable or over limits") from exc
    return _manifest(record, value)


def _delta(record, prior, current):
    try:
        return compute_delta(record.source, prior, current)
    except (ValueError, RuntimeError, OSError) as exc:
        raise HoldError("Git history or approved ref cannot be reconciled") from exc


class GitSourceBridge:
    def __init__(self, registry):
        if not isinstance(registry, SourceRegistry):
            raise ValueError("Invalid trusted registry")
        self.registry = registry

    def prepare(self, profile_id, project_id, source_id, prior_manifest=None):
        record = self.registry.resolve(profile_id, project_id, source_id, "sync")
        current = _build(record)
        delta = None
        if prior_manifest is not None:
            _manifest(record, prior_manifest)
            if prior_manifest != current:
                delta = _delta(record, prior_manifest, current)
        if _build(record) != current:
            raise HoldError("Approved ref moved during prepare")
        return {"binding": record.binding, "manifest": current, "delta": delta}

    def read_blob(self, profile_id, project_id, source_id, manifest, path, blob_sha):
        record = self.registry.resolve(profile_id, project_id, source_id, "sync")
        _manifest(record, manifest)
        if not _prefix(path) or not _sha(blob_sha):
            raise ValueError("Invalid blob request")
        item = next((f for f in manifest["files"] if f["path"] == path and f["blob_sha"] == blob_sha), None)
        if item is None:
            raise ValueError("Blob absent from approved manifest")
        current = _build(record)
        if manifest != current:
            # A reconstructs both manifests and proves the pinned commit is an ancestor.
            _delta(record, manifest, current)
        # Exact byte count + Git object SHA, not working-tree contents.
        try:
            raw = _git(record.source.repo, ["cat-file", "blob", blob_sha], item["size"])
        except (RuntimeError, OSError) as exc:
            raise HoldError("Pinned blob unavailable") from exc
        actual = hashlib.sha1(f"blob {len(raw)}\0".encode("ascii") + raw).hexdigest()
        if len(raw) != item["size"] or actual != blob_sha or not _is_text_blob(raw):
            raise ValueError("Blob verification failed")
        if _build(record) != current:
            raise HoldError("Approved ref moved during read")
        return raw


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _decode(raw):
    if len(raw) > _MAX_JSON:
        raise ValueError("JSON too large")
    def invalid_constant(_):
        raise ValueError("Invalid JSON constant")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs, parse_constant=invalid_constant)


def _emit(value):
    encoded = json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    if len(encoded) > _MAX_JSON:
        raise ValueError("Reply too large")
    sys.stdout.buffer.write(encoded + b"\n")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if len(argv) != 1:
            raise ValueError("Expected trusted registry path")
        with open(argv[0], "rb") as source:
            registry = SourceRegistry.from_document(_decode(source.read(_MAX_JSON + 1)))
        request = _decode(sys.stdin.buffer.read(_MAX_JSON + 1))
        if type(request) is not dict:
            raise ValueError("Invalid request")
        common = {"op", "profile_id", "project_id", "source_id"}
        principal = tuple(request.get(key) for key in ("profile_id", "project_id", "source_id"))
        bridge = GitSourceBridge(registry)
        if request.get("op") == "resolve":
            _exact(request, common | {"operation"})
            result = registry.resolve_binding(*principal, request["operation"])
        elif request.get("op") == "prepare":
            _exact(request, common | {"prior_manifest"})
            result = bridge.prepare(*principal, request["prior_manifest"])
        elif request.get("op") == "read_blob":
            _exact(request, common | {"manifest", "path", "blob_sha"})
            raw = bridge.read_blob(*principal, request["manifest"], request["path"], request["blob_sha"])
            result = {"blob_base64": base64.b64encode(raw).decode("ascii")}
        else:
            raise ValueError("Invalid operation")
        _emit(result)
        return 0
    except PermissionError:
        _emit({"error": "DENIED"})
    except (HoldError, OSError, RuntimeError):
        _emit({"error": "HOLD"})
    except (ValueError, TypeError, RecursionError, UnicodeError):
        _emit({"error": "INVALID"})
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
