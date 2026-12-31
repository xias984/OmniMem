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
