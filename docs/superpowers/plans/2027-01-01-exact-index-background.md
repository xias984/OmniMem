# Exact index and background queue
Goal: preserve canonical float32 bytes before publishing Chroma; recover without inference and queue archived revisions durably.
1. RED exact-vector tests: missing index rebuild, legacy migration only verified, conflict and interrupted write.
2. Implement append-only PostgreSQL payload table and shared ensure/attest. Migration adds tables only; legacy receipt remains immutable.
3. RED queue tests: deterministic identity, capacity, durable claims, bounded retries, replay after crash and scope revocation. Queue stores only exact archive metadata, not content.
4. Implement single explicitly provisioned PG worker and trusted archive resolver. No daemon or production service changes. Core synchronous cleanup remains fail-closed until separate operational continuation gate.
5. Existing regression suite, real isolated PG/Chroma with saved Nomic vectors (zero calls), verify cleanup, commit/bundle.
