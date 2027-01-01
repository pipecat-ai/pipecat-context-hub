# ChromaDB is the default vector index

**Status**: active
**Date**: 2026-02-18
**Applies to**: src/pipecat_context_hub/services/index/*, src/pipecat_context_hub/shared/interfaces.py
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20260218-design-pipecat-context-hub.md

## Decision

ChromaDB, embedded in the process, is the default vector index. The rest of the code uses it only through the `IndexWriter` and `IndexReader` protocols. Postgres is an option beside it, not a replacement: see `20261231-postgres-is-optional.md`.

## Why

- **No setup.** It persists to a local directory and needs no other process, which fits a local-first tool.
- **Metadata filters.** Its `where` clauses on fields such as `repo`, `content_type` and `path` match `IndexQuery.filters`.
- **Easy to install.** `pip install chromadb` needs no compiler or system package on macOS and Linux.
- **Maturity.** It has a large community, documentation and a stable API.
- When this was decided, its built-in use of `sentence-transformers` also counted. That no longer applies: the hub now computes embeddings itself with ONNX Runtime.

## Alternatives rejected

| Backend | Persistence | Embeddings | Maturity (February 2026) |
|---|---|---|---|
| **ChromaDB** (chosen) | Local directory | Built in | High |
| LanceDB | Lance format | External models | Medium |
| sqlite-vec | SQLite | Bring your own | Early |
| FAISS | Manual save and load | Bring your own | High |
| Qdrant (local) | Yes | Bring your own | High |

All five are local-first and usable from Python. If the package has to get smaller, sqlite-vec could share the SQLite file of the keyword index. If the index gets much larger, LanceDB stores columns and scales better.

## Consequences

- **Size.** The install was about 1 GB on macOS and 5.1 GB on Linux while `sentence-transformers` pulled in `torch`. With ONNX Runtime it is about 310 MB and 351 MB. ChromaDB still brings about 57 MB of Rust bindings, and `kubernetes` and `grpc` for a server mode that the hub never uses.
- **Speed.** FAISS is faster at a large scale. That does not matter for tens of thousands of chunks.
- **Opaque storage format.** The protocols limit the coupling, so the backend can be replaced.
- **A path, not a handle.** `PersistentClient` accepts a pathname, not an open directory descriptor. The hub therefore holds the generation lock, checks the identity of the directory and the database directly before and after it opens them, and rejects a changed generation before it can be published. A hostile local process can still replace the path in the last moment inside the native constructor. The check afterwards then fails closed, but cannot undo what the native library wrote. This is a known limit, not a claim of isolation from local attackers. Decide again when Chroma can open by descriptor or when the backend is replaced.
