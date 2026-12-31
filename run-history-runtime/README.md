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
