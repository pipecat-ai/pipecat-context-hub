# Task: Rerank the best-matching window of each chunk

**Status**: Not Started
**Component**: services/retrieval (reranker)
**Plan format**: 2
**Assigned to**: Claude
**Priority**: High
**Branch**: feature/rerank-best-window
**Created**: 2026-12-27
**Completed**: YYYY-MM-DD (fill when done)
**Review Gates**: full

## Objective

Give the cross-encoder the part of each chunk that best matches the query, instead of always its first 1,000 characters, so a correct hit whose match comes late in the chunk is no longer pushed down.

## Context

`CrossEncoderReranker._score` builds its pairs from `r.chunk.content[:1000]`. Whole functions and methods are one chunk, so text past that point is invisible to the reranker. When keyword search finds a match there, the reranker scores text that does not contain it and demotes the chunk.

### Measurements (2026-12-27, local index, 24,539 source and 30,329 code chunks)

Known-item test: each query has one target chunk, searched with only a `content_type` filter. "Automatic" queries are code comments copied verbatim from the target (one matching chunk in the corpus); "docstring" queries are the first docstring sentence; "handwritten" queries paraphrase behaviour found past token 256 of the target. The baseline simulation used exact vector search and matched the real pipeline within 2 points at top 10.

Share of queries with the target in the top 5 / top 10:

| Query set | n | Before reranking | Today (`[:1000]`) | Best word-overlap window |
|---|---|---|---|---|
| source, comment past the cut | 200 | 99% / 100% | 32% / 50% | **94% / 99%** |
| code, comment past the cut | 200 | 100% / 100% | 34% / 48% | **98% / 98%** |
| source, handwritten paraphrase | 27 | 22% / 44% | 26% / 41% | 30% / 37% |
| source, comment before the cut | 200 | 100% / 100% | 92% / 95% | 91% / 95% |
| source, docstring | 200 | 100% / 100% | 100% / 100% | 100% / 100% |
| code, comment before the cut | 200 | 100% / 100% | 98% / 99% | 98% / 99% |

- Paired sign test at top 5: source past-the-cut +125 / -1, code +128 / -1 (both p < 0.001). No significant change on the before-the-cut, docstring or handwritten sets.
- On code, top 1 for comments before the cut went from 89% to 86%.

### Alternatives measured

| Alternative | Result | Decision |
|---|---|---|
| Embed several windows per chunk, reranker unchanged | source 32% to 34%, code 34% to 38% at top 5 | Rejected: the reranker undoes the gain |
| Embed windows and rerank the best one | Best on paraphrases (26% to 44% at top 5, n=27, p=0.125); 1.9x (source) and 2.4x (code) vectors, full re-index | Deferred until a larger paraphrase set confirms it |
| Pick the window by embedding similarity, one vector per chunk | Same as word overlap on the automatic sets | Rejected: needs window embeddings at query time |
| Drop the docstring's second copy from the embedded text | No measurable change | Rejected |

### Limits of the evidence

- Verbatim comments favour keyword search, so real queries will gain less.
- The measured windows were about 200 tokens, cut with the embedding tokenizer. This plan cuts by characters, which is **not yet measured**; Phase 2 measures it.
- `search_docs` uses the same reranker and was **not measured**; Phase 2 measures it.
- Added latency was **not measured**; Phase 2 measures it.

## Requirements

- One text per candidate still reaches the model, at most 1,000 characters, so inference cost and memory do not grow. `tests/benchmarks/test_rerank_settings.py` depends on one pair per candidate.
- A chunk of 1,000 characters or fewer sends exactly the text it sends today.
- When no window shares a word with the query, the text sent is exactly `content[:1000]`.
- Selection is deterministic, and ties go to the earliest window.
- No re-index, no new model, no new dependency, no new setting.
- Returned chunks are unchanged: only the scores and their order can differ.

## Review Focus

- The three invariants above: short chunk, no overlap and one pair per candidate.
- Offsets: every character of the chunk is in at least one window, including the last characters.
- Cost on very large chunks: the largest in the local index is about 25,000 tokens, and up to 20 candidates are split per query, on the `rerank` pool under `serve --transport http`.
- Queries without ASCII words, such as Japanese, must keep today's behaviour.
- Whether the Phase 2 acceptance numbers are measured on the shipped code, not on a copy of it.

## Implementation Checklist

### Phase 1: Select the window

**Impl files:** `src/pipecat_context_hub/services/retrieval/rerank_window.py, src/pipecat_context_hub/services/retrieval/cross_encoder.py`
**Test files:** `tests/unit/test_rerank_window.py, tests/unit/test_retrieval.py`
**Test command:** `uv run pytest tests/unit/test_rerank_window.py tests/unit/test_retrieval.py tests/unit/test_search_limit.py -q`
**Validation cmd:** `uv run ruff check src/ tests/ && uv run mypy src/ tests/`
**Goal:** The reranker sees the part of the chunk that matches the query. Whenever there is no better part to show, it sees exactly what it sees today.

- Add `best_window(chunk: ChunkedRecord, query: str) -> str` in `rerank_window.py`, a pure function with no model or I/O.
- Window 1 is `content[:1000]`. Later windows start every 800 characters and hold a prefix plus content, 1,000 characters in total at most.
- Consecutive windows must leave no gap: the content part of a later window is `1000 - len(prefix)` characters, and the prefix is capped at 160, so it is always at least 840 and covers the 800-character step.
- Prefix by `content_type`: `source` uses the chunk's first line and its `Module:` line; `code` uses `# {path}`; `doc` uses the first line if it is a heading, otherwise the `title` metadata, otherwise nothing.
- Score a window by how many distinct query words it contains. Words are lowercased runs of `[a-z0-9]{3,}`, as measured. Count only the content part of later windows, so the prefix cannot win a window its place.
- Replace `r.chunk.content[:1000]` in `_score` with `best_window(r.chunk, query)`.
- Tests: the three invariants; a match in the last characters; ties; prefix per content type and its cap; the prefix not counted; an empty query; a non-ASCII query; and `_score` with a recording model, asserting one pair per candidate and that the pair holds the late match.
- Mutation check: restoring `content[:1000]` in `_score` must fail a test.

### Phase 2: Measure the shipped code

**Impl files:** `justfile`
**Test files:** `tests/benchmarks/test_rerank_window.py`
**Test command:** `uv run pytest tests/benchmarks/test_rerank_window.py -q`
**Validation cmd:** `just benchmark-rerank-window`
**Goal:** The numbers that justify the change come from the real pipeline running the shipped function, and a regression fails the benchmark.

- Add an opt-in benchmark, `PIPECAT_HUB_ENABLE_RERANK_WINDOW_BENCHMARK=1`, skipped otherwise, with a `just benchmark-rerank-window` recipe. Follow the conventions in `tests/benchmarks/test_retrieval_quality.py`.
- Run every query through `HybridRetriever` twice, with `best_window` and with it patched to `content[:1000]`. Reuse scores for identical pairs within a query.
- Query sets, 100 each with a fixed seed: source and code comments past the cut, source and code comments before it, and docs sentences past and before it. Add the 27 handwritten queries, with targets named by module, class and method because chunk ids change with each commit. Report any target that no longer resolves.
- Report top 1, 5 and 10, gains and losses with a sign test, and the time spent in `best_window` per query (median and p95).
- If an acceptance number is missed, stop and re-plan. Do not tune the window size against these same queries.

### Phase 3: Docs and smoke test

**Impl files:** `docs/reranking.md, docs/CONTRIBUTING.md, docs/smoke-test.md, docs/dev_plans/README.md, AGENTS.md, CHANGELOG.md`
**Test files:** `tests/unit/test_rerank_window.py`
**Test command:** `uv run pytest tests/ -q`
**Validation cmd:** `uv run ruff check src/ tests/ && uv run mypy src/ tests/`

- Describe the window choice and its limits in `docs/reranking.md`, and the new recipe in `docs/CONTRIBUTING.md` and `AGENTS.md`.
- Add smoke item 67: a `search-api` query that today ranks its target outside the top 10 because the match is past character 1,000. Take it from the Phase 2 run and record both ranks.
- Run the offline smoke tests and the live queries in `docs/smoke-test.md` that the pre-merge gate requires for retrieval changes.

## Technical Specifications

### Files to Modify
- `src/pipecat_context_hub/services/retrieval/cross_encoder.py` - `_score` is the only place that builds the model's text
- `justfile` - benchmark recipe beside `benchmark-rerank`
- `tests/unit/test_retrieval.py` - extend `TestCrossEncoderReranker`; no existing test asserts the text sent
- Docs listed in Phase 3

### New Files to Create
- `src/pipecat_context_hub/services/retrieval/rerank_window.py` - window choice
- `tests/unit/test_rerank_window.py` - its tests
- `tests/benchmarks/test_rerank_window.py` - opt-in quality benchmark

### Architecture Decisions
- **Characters, not tokens.** This avoids tokenizing every candidate again. It also makes window 1 exactly today's text, so short chunks cannot regress.
- **One window per candidate.** Scoring every window and keeping the best would multiply inference by the window count.
- **A new helper for words.** `rerank.py:84` extracts only code-like symbols and `fts.py:634` only splits on spaces; neither counts distinct words.
- **Applies to every tool.** `search_docs`, `search_api`, `search_examples` and `get_code_snippet` all reach the reranker through `HybridRetriever._rerank_raw`. For multi-concept queries each concept is reranked on its own, so each picks its own window.

### Dependencies
- None.

### Integration Seams

| Seam | Writer (task) | Caller (task) | Contract |
|------|---------------|---------------|----------|
| `best_window` | Phase 1 | `CrossEncoderReranker._score` | Pure, never raises on any content or metadata, returns at most 1,000 characters |
| `best_window` patch point | Phase 1 | Phase 2 benchmark | `_score` looks the function up at call time, so the benchmark can swap it |
| Pairs per candidate | Phase 1 | `test_rerank_settings.py` `_PairRecorder` | Exactly one |

### Out of Scope
- **Hit previews.** `search_docs` (`[:300]`), `search_api` (`[:500]`) and example summaries (`[:200]`) still show the start of the chunk, so a hit can rank well while its preview does not show why. This changes tool output, so it gets its own plan.
- **Keyword matching.** `fts.py` requires every query word to match, and returned nothing for all 27 handwritten queries. Worth its own measurement.
- **Window embeddings.** See Alternatives measured.

## Testing Notes

### Test Approach
- Unit tests for the pure function and for the pairs `_score` builds
- Opt-in benchmark on the real index for ranking and latency
- Live smoke queries through the working-tree CLI

## Acceptance Criteria

- The three invariants hold in unit tests, and the mutation check fails without the change.
- Source and code comments past the cut: at least 80% in the top 5 (today 32% and 34%).
- Every before-the-cut set, docs included: top 5 no more than 2 points below today, and no significant loss (p < 0.05).
- Docs past the cut: no significant loss.
- Handwritten set: no significant loss at top 10.
- `best_window` adds at most 50 ms per query at p95, across all candidates.
- The full suite, `ruff` and `mypy` pass, and docs are updated.

<!-- Everything below is the workspace: edits here do NOT invalidate the review marker. -->

## Progress

- [ ] Phase 1: Select the window
- [ ] Phase 2: Measure the shipped code
- [ ] Phase 3: Docs and smoke test

## Findings

- (append findings here as work proceeds)

## Issues & Solutions

## Final Results
