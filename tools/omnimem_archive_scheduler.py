"""A bounded explicit host tick, not an always-on daemon or a dispatch API."""
from nova_core.runtime.archive_pending import ArchivePending
from tools import omnimem_run_history as h

def require_done(job,phase):
    status=job.get("status")
    if status in ("pending","running","retry"):
        raise ArchivePending(phase,job.get("index_id"))
    if status!="done":raise h.HistoryHold("archive job unavailable or held")
    # Validate binding even when done; cleanup still performs independent
    # archive, receipt, scope, vector and retained-evidence readback.
    ArchivePending(phase,job.get("index_id"))

class ArchiveScheduler:
    def __init__(self,worker,run):
        from tools.omnimem_history_queue import IndexQueue
        if not isinstance(worker.queue,IndexQueue) or not isinstance(run.queue,IndexQueue):
            raise ValueError("persistent archive queues required")
        self.queues={"worker":worker.queue,"pre":run.queue,"final":run.queue}

    def drain(self):
        """At most one job per scope, shared DB CPU lock; no campaign effect."""
        return {"worker":self.queues["worker"].drain_once(),"run":self.queues["pre"].drain_once()}

    def tick(self,campaign,host):
        from nova_core.private_pilot.atomic_campaign import AtomicCampaign
        from nova_core.private_pilot.atomic_campaign_linux import LinuxAtomicCampaignHost
        if not isinstance(campaign,AtomicCampaign) or not isinstance(host,LinuxAtomicCampaignHost) or getattr(host,"archive_scheduler",None) is not self or campaign.store is not host.store:
            raise h.HistoryDenied("unbound scheduler")
        # No model dispatch, no proof-only rerun, no new lot; one durable phase
        # can advance per scheduler wake. Revocation/uncertainty fail closed.
        report=self.drain();state=campaign.status()
        if state["state"]!="archive_pending":return {"queues":report,"campaign":state}
        pending=state["archive"];queue=self.queues[pending["phase"]]
        # A committed native marker can precede a failed queue transaction.
        # Only a positively absent scoped row permits recreating it in the
        # exact recovery-only lane; denial/DB uncertainty never does.
        job=queue.status_or_missing(pending["index_id"])
        if job is not None and job["status"]!="done":return {"queues":report,"campaign":state,"archive":job}
        result=campaign.resume_archive(host)
        return {"queues":report,"campaign":result}
