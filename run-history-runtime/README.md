# NovaCore run history — D1 candidate
A trusted host maps an authorized profile/project/source/repository to one
absolute SQLite registry and artifact directory, and declares relative path
prefixes. Use read_snapshot for a transaction-consistent read-only projection.
It reads exact native schema, hashes only authorized confirmed file content,
verifies content-addressed evidence (no raw bytes are exported), retains known
event metadata and marks unknown types without their payload. Active or
suspended runs may be archived but are never considered complete. Native
SQLite statuses are active/suspended/completed: a failed task event is NOT a
terminal failed run just because its last event is failure.

PostgresHistoryArchive.sync rechecks grants, archives immutable snapshots,
rejects rewrites or regressive watermarks and reads back after commit. A
dedicated runtime role receives SELECT/INSERT only; administrator applies
ARCHIVE_SCHEMA separately. Exact lookup with scope, run ID and digest, or
latest verified snapshot, does not depend on source workspace. Digest proves
the projected record, not a backup of raw artifacts. No timestamp is invented
if the native registry does not have one. The caller must use a pinned,
host-owned source mapping and authorization callback; no public endpoint.

archive_ready means the source completion evidence was verified when read;
it is NOT a cleanup permit. D2 must connect actual durable receipt ledger,
automatic source scan/event binding, persistent evidence retention and index
state. E must independently verify a durable archive+evidence receipt before
deletion. Failure or uncertain state retains the original workspace. No
production migration, scheduler, semantic embedding, or raw database export.
Qualification.py uses real native NovaCore store (synthetic runs) and an
isolated PostgreSQL 17 database; the phase2 restart is performed by the host.

## D2 reconciliation and index candidate

Host config provides trusted HistorySource bindings, one dedicated durable
evidence root outside each run workspace, scoped authorization, a terminal
event verifier returning (Scope, run_id), and an embedding fingerprint plus
explicit embedding callable. HistoryCoordinator.tick performs bounded
scope-filtered SQLite scans with a rotating cursor; notify resolves verified
event identifiers only. No timer is started by the module. One coordinator
owner, serial admission; periodic scans recover missed events. The same
immutable PG snapshots from D1 are indexed into one Chroma collection per
scope and embedding fingerprint; exact readback and PG index receipt bind
archive hash, vector hash and index ID. Search hits are rehydrated from
PostgreSQL and checked against both index and receipt. Read-only lookups do
not create collections. No raw file content, provider payload or raw proof
is embedded; only projected history data. Missing embedding or missing
stored index never silently falls back.

The durable evidence directory is a trusted host retention location. D2
verifies the exact bytes there via the projected digest; it never
automatically copies potentially sensitive proof logs or authorizes deletion.
Missing evidence, suspended/uncertain run, changed content, index mismatch,
or rejected access are HOLD. A good attestation returns HOLD_E_REQUIRED:
E must re-verify the terminal native journal/receipt, latest snapshot and
durable content before deleting only its owned run resources. Actual durable
artifact retention (allowlisted evidence) and actual host ledger/scheduler
connection remain release gates. Synthetic qualification uses an explicitly
retained test artifact only; no real embedding, no operational data.

## Local Nomic CPU embedding port

For the archive-required host, use `tools.omnimem_nomic_embedding.NomicCPUEmbedding`
with an explicitly provisioned *dedicated* loopback Ollama instance. The adapter
does not start or download a model, access cloud inference, silently truncate,
or substitute another embedding. It checks version, exact model manifest
digest, one-model isolation and zero VRAM before/after each request, with
`num_gpu=0`; document/query prefixes and runtime parameters are part of the
index fingerprint. Chroma stores the actual validated float32 vector and the
PostgreSQL receipt binds that vector to the exact archive SHA.

```python
embedding = NomicCPUEmbedding(
    "http://127.0.0.1:11435",
    digest=approved_manifest_sha,
    version=approved_ollama_version,
    dimensions=768,
    num_thread=2,
)
archive_config = {**approved_private_port_config,
                  "embed": embedding, "fingerprint": embedding.fingerprint}
query_vector = embedding.query("find the archived run")
```

A different model/version/CPU configuration yields a different index
fingerprint; it must not overwrite previously attested vectors. Input longer
than the bounded adapter contract, or the model's actual untruncated context
limit, returns HOLD, not a truncated archive. Long histories will require a
deliberate chunking/projection policy. The existing codebase ingestion path and
vector DB are not automatically migrated by this adapter.

The MSI CPU qualification and separate real PG/Chroma persistence test use
synthetic history, never user documents. Installer provisioning of Ollama on
ARM64, actual project grants/storage, and release activation remain separate.

### Exact index reconstruction and durable history outbox
Host-owned additive migration: apply `INDEX_VECTOR_MIGRATION` and
`QUEUE_SCHEMA` before using the new candidate; grant only SELECT/INSERT on
the canonical payload and receipt tables, SELECT/INSERT plus UPDATE(status,
attempts) on the queue table and sequence usage. No implicit migration.
Canonical vector bytes are network-order float32, bounded and SHA256-checked.
An existing legacy receipt can be migrated only if its Chroma readback matches
the immutable receipt. If both legacy bytes and the index are lost, HOLD;
never replace an old receipt with a new embedding. A missing Chroma index
after migration is reconstructed from the retained exact bytes, without calls
to the embedding model; conflicting existing vectors remain HOLD.

The host instantiates IndexQueue for one provisioned scope and a trusted
exact archive lookup. HistoryCoordinator.enqueue_event and WorkerArchive.enqueue
return a durable job without embedding; scheduler invokes drain_once (one job
per wake) explicitly. The global PostgreSQL advisory lock serializes history
workers across scopes; enqueue has its own short scope lock. Retry/hold and
attempt counters survive restart; capacity includes HOLD until operator
reconciliation. No job opens a network listener or dispatches a model on
import. Rebuild uses completed job, matching archive and saved payload; no
embedding. Existing synchronous cleanup route remains unchanged in its
state machine and continues to require exact archive/index attestation.
A subsequent gate must wire the queue scheduler and guarded
CHECKPOINTED/ARCHIVE_PENDING continuation; this candidate does not change
production services or claim background cleanup or codebase reconstruction.

### Archive-required background host seam (candidate)
`archive_ports(..., background=True)` creates both durable queues using the
same scope and embedding fingerprint as the archive adapters. The worker
and finalizer callbacks return no attestation while the exact job is pending.
The native Core's archive_pending state persists the phase and index ID.
A host created by `build_archive_campaign_host` exposes
`host.archive_scheduler.tick(campaign, host)`: bounded processing of one
job per scope, then only the same active campaign lot if the exact job is
done. This still revalidates the native capture, receipt, scope and index
before cleanup. The scheduler cannot admit provider work or a later lot.
If the worker or index is unavailable, no legacy downgrade is allowed.
No service/timer is installed by this API. Deployment requires the additive
payload and queue migrations, exact trusted configuration and a provisioned
scheduler invocation. The eventual Docs Writer r3 consumes the native
verified final receipt and its timestamp, not the queue's retry timestamp.

## Test surfaces and pinned integration

The ordinary Python suite is standalone: from the OmniMem repository root,
run `python3 -m pytest` in a Python 3.12+ environment with pytest installed.
It collects `tests/` only and does not import the private NovaCore runtime.

The three native archive/cleanup integration modules live in `cross_repo/`,
outside default collection. They require the compatible NovaCore and
RunControl source trees and their qualified Python dependency environment.
Do not install or substitute unpinned versions. On the authorized Linux host,
resolve exact checkout revisions from the private integrated release manifest,
verify their HEADs match those pins and the worktrees are clean, then run:

```sh
# CORE_SRC and RUNCONTROL_SRC are absolute paths to the respective src/ folders.
PYTHONPATH="$CORE_SRC:$RUNCONTROL_SRC${PYTHONPATH:+:$PYTHONPATH}" python3 -m pytest cross_repo
```

This suite must be invoked explicitly by an integrated release qualification;
missing private dependencies are errors, never silently skipped. The shared
synthetic history fixtures remain in the standalone suite.
