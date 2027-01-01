# Durable codebase index and revision queue
Goal: preserve exact indexed revisions, rebuild lost Chroma from PostgreSQL, and persist jobs per authorized observed commit.
- RED storage tests: active and retired recovery, missing legacy source HOLD, corruption refusal, no embedding. Use existing scoped pointer/stage design.
- Persist immutable canonical float32 payload when sealing stage, validate before CAS. Explicit repair of exact scoped active/retired stages only; no pointer promotion or new embedding.
- Queue per scope, principal/ref/binding/commit identity; dedup, capacity, durable claims, exact current commit guard (moved tip is superseded, not indexed under old job). Reuse coordinator periodic reconciliation and serialize with history worker advisory lock. No public new endpoint or production scheduler launch.
- Test existing Python and Node regression as applicable, real two-source PG/Chroma lab loss/rebuild and queue claims/restart; clean only fixture resources, bundle and receipt.
