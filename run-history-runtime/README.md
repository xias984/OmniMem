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
