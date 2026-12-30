# Vector Backend Selection: ChromaDB

**Decision:** Use ChromaDB as the local vector index backend for v0.

**Date:** 2026-02-18

## Options Considered

| Backend | Local-first | Python-native | Persistence | Embedding support | Maturity |
|---|---|---|---|---|---|
| **ChromaDB** | Yes | Yes | Yes (local dir) | Built-in sentence-transformers | High |
| LanceDB | Yes | Yes | Yes (Lance format) | Via external models | Medium |
| sqlite-vec | Yes | Yes (C ext) | Yes (SQLite) | No (BYO vectors) | Early |
| FAISS | Yes | Yes (C++ binding) | Manual save/load | No (BYO vectors) | High |
| Qdrant (local) | Yes | Yes (Rust binary) | Yes | No (BYO vectors) | High |

## Rationale

1. **Zero-config local persistence.** ChromaDB persists to a local directory with no external process required. Aligns with the "local-first hackathon" v0 requirement.

2. **Built-in embedding support.** ChromaDB integrates with `sentence-transformers` out of the box, so ingestion can embed and store in one call. No separate embedding pipeline needed in v0.

3. **Metadata filtering.** ChromaDB supports `where` clauses on metadata fields (`repo`, `content_type`, `path`), which maps directly to the `IndexQuery.filters` contract.

4. **Python-native.** No Rust/C++ compilation step. `pip install chromadb` works on macOS/Linux without system dependencies.

5. **Ecosystem maturity.** Large community, well-documented, stable API.

## Trade-offs

- **Heavier dependency** than sqlite-vec. Originally ~1 GB (macOS) / 5.1 GB (Linux) because `sentence-transformers` pulled `torch` and, on Linux, 15 `nvidia-*` CUDA packages plus `triton`. Running the same models through ONNX Runtime instead cut this to ~310 MB / ~351 MB. Acceptable for a dev tool; still not ultra-lightweight, since chromadb itself contributes ~57 MB of Rust bindings plus `kubernetes`/`grpc` for a server mode the hub never uses.
- **Not as fast as FAISS** for large-scale vector search. Not a concern at v0 scale (tens of thousands of chunks, not millions).
- **Coupling risk.** ChromaDB's internal storage format is opaque. Mitigated by coding against `IndexWriter`/`IndexReader` protocols so the backend can be swapped in v1.
- **Native pathname boundary.** ChromaDB's `PersistentClient` accepts a
  pathname, not an already-open directory descriptor. The hub therefore holds
  the generation lock, validates the directory/database identities immediately
  before and after construction, and rejects a changed generation before it
  can be published. A hostile local process can still replace the pathname in
  the native constructor's final TOCTOU window; the post-open identity check
  then fails closed, but cannot undo bytes a native library may have touched.
  This is a bounded residual of the current Chroma API, not an assertion of
  arbitrary local-attacker isolation. Revisit when Chroma exposes descriptor-
  relative/open-by-handle support or when the vector backend is replaced.

## Postgres as an option (2026-12-28)

`PIPECAT_HUB_DATABASE_URL` moves the whole index, vectors and keywords, to Postgres with
pgvector. ChromaDB with SQLite stays the default, because it needs no server. Decisions
made there, measured on the default corpus of 28,392 records:

- **No approximate vector index.** An HNSW index lost matches when a search was filtered.
  Comparing every vector takes about 30 ms at this size.
- **BM25 in SQL, with FTS5's tokenizer.** Postgres's own `ts_rank` gave the same first
  20 results in at most 12 of 56 test queries; repeating FTS5's formula gives them in all 56.
- **One set of tables for each refresh**, replaced in one step, so searches continue during a
  refresh and never see half of one.

## v1 Considerations

If v1 needs lighter packaging or higher throughput, consider:
- **sqlite-vec** for a single-file solution that shares the SQLite FTS5 database.
- **LanceDB** for columnar storage with better large-scale performance.

The `IndexWriter`/`IndexReader` protocol abstraction makes this swap straightforward.
