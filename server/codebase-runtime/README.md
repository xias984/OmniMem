# Private codebase runtime (opt-in)

The legacy server and its routes are unchanged. Install this dependency-only
package from its lock in the separately authorized host installation. The
sidecar is **disabled by default** and has no import-time listener. The host
instantiates `createConfiguredCodebaseHost` with a dedicated PostgreSQL pool
(pg 8.16.3), the existing Chroma client (1.10.5), an absolute Python 3.12
executable, trusted source registry path and code root, explicit embedding
functions, an authenticated session/service identity resolver and a fresh
operation-specific grant callback. Do not use the legacy global API token as
a profile identity. The host owns the private Unix socket, filesystem access
and runtime lifetime; no public TCP listener or arbitrary caller arguments.
Registry change/revocation fails closed until an explicit host rebind.
Install `CODEBASE_STORAGE_SCHEMA` separately using a migration administrator:
the runtime role receives SELECT/INSERT/UPDATE only on the two owned tables,
no CREATE or DELETE. Never migrate on application startup.
Production activation, real embedding and automatic triggering are not part of C2.

## Automatic reconciliation (C3)

Opt in with a host-owned `coordinatorConfig`: registered source IDs, explicitly
authorized service principal per source, stable approved ref ID, and a
trusted terminal-receipt verifier that resolves the receipt ID to exactly
`{project_id,source_id,ref_id}`. The host calls `coordinator.notify(receiptId)`
and wakes `coordinator.tick()`; one periodic tick scans due sources and covers
missed events. No timers or listeners are started by this code. Run **one**
scheduler owner; tick coalesces overlapping calls and serializes all sources.
On restart a new tick compares real Git ref with the durable index, not an
in-memory event. Status reports the as-of verified local commit, active
generation and freshness; any unavailable or changed pointer is not current.
A failed attempt backs off; there is no remote fetch, implicit retry within
a tick, fallback model, dirty branch indexing or production activation.

Manual sync and query share a nonblocking lane with scheduled sync when the coordinator is enabled; busy requests return HOLD, not a second embedding.

### Durable published revisions and indexed-job scheduler (opt-in)
Use the additive `CODEBASE_PAYLOAD_MIGRATION` and `CODEBASE_QUEUE_SCHEMA`
as operator-owned migrations. Grant only SELECT/INSERT on immutable
`om_codebase_payload`, SELECT/INSERT and UPDATE(status,attempts,next_at)
on `om_codebase_job`, sequence usage; no DELETE on either. New published
stages retain exact chunk provenance and canonical float32 network-order bytes
(64 MiB total bounded payload); the existing receipt and pointer CAS bind that
payload. A host-authorized `rebuildRevision(binding,{stage_id})` restores active
or retired exact stages from PostgreSQL, validates every existing chunk and
does not overwrite conflicts or change the active pointer. Legacy migrations
require the intact index and matching receipt; absent legacy data stays HOLD.
The explicit repair port is not exposed as a new HTTP route.

Configure `coordinatorConfig.durableJobs` to opt in to the existing coordinator
with durable scope/principal/ref/binding/commit jobs. Only the exact observed
approved tip can be indexed; if it moves before execution the old job becomes
superseded, not falsely attributed to the next revision. Already indexed
revisions remain retained. Queue claims/retry/backpressure are durable, and
the PostgreSQL worker advisory lock is shared with the Python history queue.
A full queue drains existing work before accepting newer revisions. Job status
is visible to authorized readers; existing scheduler must be invoked by the
host. A separate operational release gate must wire the host timer and
NovaCore's archive-pending continuation. This candidate neither installs the
timer nor changes a production service.

## Portable test interpreter

From `server/`, `npm test` runs the real Git bridge tests on Linux using
Python 3.12+ from PATH (and Git at /usr/bin/git). To select another supported
interpreter, set `OM_FIXTURE_PYTHON` to its absolute executable path.
Missing or invalid Python on Linux fails the bridge tests rather than faking
a pass. Only the two Linux-specific bridge tests are explicitly skipped on
other operating systems; the private route test still runs. No model or
external services are required for these fixtures.
