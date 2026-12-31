# Rerank one window of each chunk, chosen by word overlap

**Status**: active
**Date**: 2026-12-31
**Applies to**: src/pipecat_context_hub/services/retrieval/rerank_window.py, src/pipecat_context_hub/services/retrieval/cross_encoder.py, tests/benchmarks/test_rerank_window.py
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20261227-feature-rerank-best-window.md

## Decision

The cross-encoder gets exactly one text for each candidate, of at most 1,000 characters: the window of the chunk that contains the most distinct words of the query. The start of the chunk is used unless a later window has more of them, and at least one that the start lacks. This holds for every search tool.

## Why

- Whole functions are one chunk, and the reranker used to see only the first 1,000 characters. A correct hit whose match came later was pushed down.
- For queries that match text past that point, the right result was in the top 5 for 12% to 36% before and for 93% to 99% after.
- It needs no re-index, no new model and no setting, and takes 1.5 ms of a search at p95.

## Alternatives rejected

- **Scoring every window and keeping the best.** Inference would grow with the number of windows.
- **Embedding several windows, reranker unchanged.** Top 5 rose only from 32% to 34% for source code, because the reranker undoes the gain.
- **Embedding windows and reranking the best one.** It was best on paraphrased questions, but on only 27 of them (p = 0.125), and needs 1.9 to 2.4 times the vectors. Postponed until a larger set confirms it.
- **Choosing the window by embedding similarity.** Same result as word overlap on the automatic sets, but needs embeddings at query time.
- **Windows in tokens.** Every candidate would be tokenized twice.

## Consequences

- A chunk of 1,000 characters or fewer sends the same text as before.
- Only whole words of ASCII letters and digits with three characters or more count, without a fixed list of common words. A query without any, such as one in Japanese, uses the start of each chunk.
- Known cost: of 500 queries that match the start of a chunk, 7 slipped from first place to second or third, and one rose to first. Paraphrased questions gain little.
- After a change to `rerank_window.py` or `cross_encoder.py`, run `just benchmark-rerank-window`. The unit tests cannot show a loss of ranking quality.
