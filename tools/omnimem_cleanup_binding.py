"""Private host adapter binding E1 cleanup to fresh D2 evidence.

A trusted launcher supplies a sealed acquisition inventory and a live lease
resolver. No claim is accepted from a model or a public API. The runtime
launcher/lease persistence hook is deliberately outside this module.
"""
from dataclasses import dataclass
from pathlib import Path
from tools import omnimem_run_history as h, omnimem_history_sync as s
from nova_core.run_cleanup import CleanupHold, digest

@dataclass(frozen=True)
class CleanupBinding:
    source: s.HistorySource
    run_id: str
    operation_id: str
    release_id: str
    lease_id: str
    inventory_sha256: str
    lease_state: str

class CleanupAuthority:
    def __init__(self, binding, resolve_lease, coordinator):
        self.binding=binding
        self.resolve_lease=resolve_lease
        self.coordinator=coordinator

    def _check_binding(self):
        b=self.binding
        if not isinstance(b,CleanupBinding) or not isinstance(b.source,s.HistorySource):
            raise CleanupHold("unbound source")
        h._run_id(b.run_id)
        if (b.lease_state!="released" or not all(h._id(x) for x in
            (b.operation_id,b.release_id,b.lease_id)) or not isinstance(b.inventory_sha256,str)
            or not h._SHA256.fullmatch(b.inventory_sha256)):
            raise CleanupHold("lease not released or invalid acquisition")
        if self.resolve_lease(b.run_id)!=b:
            raise CleanupHold("lease or inventory changed")
        c=self.coordinator
        if c.sources.get(b.source.binding.scope)!=b.source:
            raise CleanupHold("registered source binding changed")
        h._allow(c.authorize,b.source.binding.scope,"read")
        return b

    def verify(self, manifest):
        try:
            b=self._check_binding()
            terminal_shape={"run_id","archive_sha256","base","outcome","resources","terminal"}
            if (not isinstance(manifest,dict) or set(manifest) not in ({"run_id","archive_sha256","commit","ref","resources"},{"run_id","archive_sha256","commit","ref","resources","terminal"},terminal_shape)
                or manifest["run_id"]!=b.run_id or digest(manifest["resources"])!=b.inventory_sha256):
                raise CleanupHold("manifest does not match host acquisition")
            source=b.source.binding;scope=source.scope;c=self.coordinator
            # Native ledger and proof roots must survive every deletion; never
            # accept a manifest whose worktree contains the authority/evidence.
            for resource in manifest["resources"]:
                if resource["kind"] in ("worktree","stage"):
                    tree=Path(resource["id"]).resolve()
                    if any(p.resolve().is_relative_to(tree) for p in
                           (source.database,source.artifacts,b.source.retained_root)):
                        raise CleanupHold("cleanup would remove authority or proof")
            fresh=h.read_snapshot(source,b.run_id,c.authorize)
            record=fresh["record"]
            terminal=manifest.get("terminal","completed")
            if terminal=="publication_sealed":
                seals=[e for e in record["events"] if e["kind"]=="publication_sealed"]
                if (record["status"]!="active" or len(seals)!=1 or seals[0]["lease_id"]!=b.lease_id
                    or seals[0]["inventory_sha256"]!=b.inventory_sha256
                    or seals[0]["seq"]!=record["watermark"]):
                    raise CleanupHold("sealed publication not bound to host lease")
            elif terminal=="execution_sealed":
                seals=[e for e in record["events"] if e["kind"]=="execution_sealed"]
                if (record["status"]!="active" or len(seals)!=1 or seals[0]["lease_id"]!=b.lease_id
                    or seals[0]["inventory_sha256"]!=b.inventory_sha256 or seals[0]["seq"]!=record["watermark"]
                    or seals[0]["base"]!=manifest["base"] or seals[0]["outcome"]!=manifest["outcome"]):
                    raise CleanupHold("terminal seal not bound to host lease")
            elif terminal!="completed" or record["status"]!="completed":
                raise CleanupHold("native run not terminal")
            if (record["operation_id"]!=b.operation_id or record["release_id"]!=b.release_id
                or record["archive_ready"] is not True
                or fresh["sha256"]!=manifest["archive_sha256"]):
                raise CleanupHold("native terminal record not bound")
            publications=[e for e in record["events"] if e["kind"]=="published"]
            if (terminal=="execution_sealed" and publications) or (terminal!="execution_sealed" and (len(publications)!=1 or publications[0]["commit"]!=manifest["commit"] or publications[0]["ref"]!=manifest["ref"])):
                raise CleanupHold("native publication mismatch")
            if c.archive.latest(scope,b.run_id,c.authorize)!=fresh:
                raise CleanupHold("archive not identical to native snapshot")
            proof=s.verify_retained(record,b.source.retained_root)
            expected={"run_id":b.run_id,"archive_sha256":fresh["sha256"],"evidence":proof,
                      "index":"verified","retained":True,"cleanup":"HOLD_E_REQUIRED"}
            if c.attest(scope,b.run_id)!=expected:
                raise CleanupHold("D2 proof mismatch")
            if (c.archive.latest(scope,b.run_id,c.authorize)!=fresh
                or h.read_snapshot(source,b.run_id,c.authorize)!=fresh):
                raise CleanupHold("source or archive changed during verification")
            self._check_binding()
            fields={"base":manifest["base"],"outcome":manifest["outcome"]} if terminal=="execution_sealed" else {"commit":manifest["commit"],"ref":manifest["ref"]}
            return {"run_id":b.run_id,"archive_sha256":fresh["sha256"],**fields,
                    "terminal":terminal,"index":"verified","retained":True}
        except CleanupHold:
            raise
        except (h.HistoryDenied,h.HistoryHold,OSError,ValueError,TypeError,KeyError,AttributeError,RuntimeError) as exc:
            raise CleanupHold("native cleanup proof unavailable") from exc
