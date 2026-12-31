# Task: Rerank the best-matching window of each chunk

**Status**: In Review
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

In this table "the cut" is the end of the embedding input (about token 254), not character 1,000, and every automatic query comes from a Python file. The figures support the idea; the shipped rule is measured in Phase 2.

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

- **Python only.** Of 30,329 code chunks, 5,539 are Python and about 23,000 are TypeScript, JavaScript or JSON. Phase 2 measures TypeScript as its own set.
- **The measured rule is not the planned one.** It counted words in the prefix, used the first 254 tokens as window 1, cut later windows at about 200 tokens, and stopped after 40 windows. This plan counts content only, uses `content[:1000]` as window 1, cuts by characters and has no window limit.
- Verbatim comments favour keyword search, so real queries will gain less.
- **Open assumption:** that word overlap finds the relevant window for natural-language questions. The handwritten set neither confirms nor refutes it. Common words such as "the" count as overlap; Phase 2 reports how often they alone move the window.
- `search_docs`, added latency, model time and the effect on `low_confidence` were not measured. Phase 2 measures them.

## Requirements

- Exactly one text of at most 1,000 characters per candidate reaches the model.
- A chunk of 1,000 characters or fewer sends exactly the text it sends today, so its own score cannot change. Its rank can, because other chunks' scores can.
- When no later window contains more distinct query words than `content[:1000]`, the text sent is exactly `content[:1000]`.
- Selection is deterministic, and ties go to the earliest window.
- No re-index, no new model, no new dependency, no new setting.
- Chunk content and metadata are unchanged. Scores, order, which hits fall inside `limit`, `confidence` and `low_confidence` can change.

## Review Focus

- The three invariants above: short chunk, no better window and one pair per candidate.
- Offsets: every character of the chunk is in at least one window, including the last characters.
- Cost on very large chunks: the largest in the local index is about 100,000 characters, and up to 20 candidates are split per query, on the `rerank` pool under `serve --transport http`.
- Queries without ASCII words, such as Japanese, must keep today's behaviour.
- `evidence.py` turns absolute rerank scores into `confidence` and `low_confidence`.
- Whether the Phase 2 acceptance numbers are measured on the shipped code, not on a copy of it.

## Implementation Checklist

### Phase 1: Select the window

**Impl files:** `src/pipecat_context_hub/services/retrieval/rerank_window.py, src/pipecat_context_hub/services/retrieval/cross_encoder.py`
**Test files:** `tests/unit/test_rerank_window.py, tests/unit/test_retrieval.py`
**Test command:** `uv run pytest tests/unit/test_rerank_window.py tests/unit/test_retrieval.py tests/unit/test_search_limit.py -q`
**Validation cmd:** `uv run ruff check src/ tests/ && uv run mypy src/ tests/`
**Goal:** The reranker sees the part of the chunk that matches the query. When no later window shares more query words, it sees exactly what it sees today.

- Add `best_window(chunk: ChunkedRecord, query: str) -> str` in `rerank_window.py`, a pure function with no model or I/O.
- Window 1 is `content[:1000]`. Later windows start every 800 characters and hold a prefix plus content, 1,000 characters in total at most.
- Consecutive windows must leave no gap: the content part of a later window is `1000 - len(prefix)` characters, and the prefix is capped at 160, so it is always at least 840 and covers the 800-character step.
- Build the prefix from metadata, never by parsing content: `source` uses `module_path` with the class and method name, `code` uses `path`, `doc` uses `title` and `section`. Any other type gets none. Skip values that are missing, empty or not strings. The 160 cap includes the trailing newline.
- `cross_encoder.py` imports `best_window` at module level, and tests and the benchmark patch `cross_encoder.best_window`.
- Score a window by how many distinct query words it contains. Words are lowercased runs of `[a-z0-9]{3,}`, as measured. Count only the content part of later windows, so the prefix cannot win a window its place.
- Replace `r.chunk.content[:1000]` in `_score` with `best_window(r.chunk, query)`.
- Tests for `best_window`:
  - the three invariants, ties, an empty query, a non-ASCII query, the prefix per content type, its cap, and the prefix not counted
  - a sweep: a unique query word at every offset of chunks of 1,000, 1,001, 1,800, 1,801 and 3,000 characters, with no prefix and with a capped one; the returned text always holds the word and never exceeds 1,000 characters
  - never raises: empty content, metadata missing, `None` or not a string, `readme` content, a very long first line
- Tests for `_score` with a recording model: one pair per candidate, the pair holds the late match, and each returned chunk equals its input.
- Mutation check: restoring `content[:1000]` in `_score` must fail a test.

### Phase 2: Measure the shipped code

**Impl files:** `justfile, tests/conftest.py`
**Test files:** `tests/benchmarks/test_rerank_window.py, tests/benchmarks/fixtures/rerank_window_queries.json, tests/unit/test_config.py`
**Test command:** `uv run pytest tests/benchmarks/test_rerank_window.py tests/unit/test_config.py -q`
**Validation cmd:** `just benchmark-rerank-window`
**Goal:** The numbers that justify the change come from the real pipeline running the shipped function, and a regression fails the benchmark.

- Add an opt-in benchmark, `PIPECAT_HUB_ENABLE_RERANK_WINDOW_BENCHMARK=1`, with an optional JSON report path in `PIPECAT_HUB_RERANK_WINDOW_OUTPUT`, and a `just benchmark-rerank-window` recipe. Register both variables in `tests/conftest.py` and the module in `_KNOWN_BENCHMARK_MODULES`; otherwise the variables are wiped and the run skips. The validation output must show a pass, not a skip.
- Follow the setup of `tests/benchmarks/test_rerank_settings.py`: `open_index_for_export`, cached weights, and a `CrossEncoderReranker(enabled=True)` with the configured model and `top_n`. When opted in, a missing index or model is a failure.
- "The cut" is character 1,000 of the chunk content. Run each query twice through `HybridRetriever`, with `best_window` and with it patched to `content[:1000]`. The second is the baseline for every criterion. Reuse scores for identical pairs within a query.
- Prove that both arms ran: the reranker is enabled before and after, the baseline sent exactly `content[:1000]` for every candidate, and the arms sent different text on every past-the-cut set.
- Sampled sets, 100 queries each with a fixed seed; fewer than 100 is a failure. Past and before the cut for each of: Python `source` comments, Python `code` comments, TypeScript/JavaScript `code` comments, and `doc` sentences. A query has at least 6 words and occurs once in one chunk of its content type. "Past" starts at or after character 1,000; "before" ends at or before it, in a chunk longer than 1,000 characters.
- Handwritten set: the 27 queries, committed as a fixture with repo, path, module, class, method and evidence text. Fewer than 24 resolving is a failure; name those that do not.
- No-answer set: at least 10 questions about unrelated subjects, in the same fixture.
- Report per set: top 1, 5 and 10 for both arms, gains and losses with a sign test, and the share with `low_confidence`. Report how often the window moved, and how often only common words moved it. Print, and write to the JSON report, each gained and lost query with its target and both ranks, plus the indexed `pipecat` commit and the repository commit.
- Time `best_window` per search (median and p95), for a five-concept query, and for 20 candidates at the largest indexed chunk size. Report model time and tokens per pair for both arms.
- Assert every numeric acceptance criterion from named constants, with the set and figure in the message.
- Run `just benchmark-rerank` and `just benchmark-http-load` with and without the change and record both.
- If an acceptance number is missed, stop and re-plan. Do not tune the window against these same queries.

### Phase 3: Docs and smoke test

**Impl files:** `docs/reranking.md, docs/CONTRIBUTING.md, docs/smoke-test.md, docs/dev_plans/README.md, AGENTS.md, CHANGELOG.md`
**Test files:** `tests/unit/test_rerank_window.py`
**Test command:** `uv run pytest tests/ -q`
**Validation cmd:** `uv run ruff check src/ tests/ && uv run mypy src/ tests/`

- Describe the window choice and its limits in `docs/reranking.md`, and the new recipe in `docs/CONTRIBUTING.md` and `AGENTS.md`.
- Add smoke item 67: a `search-api` query that today ranks its target outside the top 10 because the match is past character 1,000. Take it from the Phase 2 run and record both ranks.
- Freeze the same failure as a unit test: the item 67 query and the real chunk text in `tests/unit/test_rerank_window.py`, asserting that the returned window holds the match.
- Run the offline smoke tests and the live queries in `docs/smoke-test.md` that the pre-merge gate requires for retrieval changes.
- After the review gates converge, run `just benchmark-rerank-window` again if `rerank_window.py` or `cross_encoder.py` changed since the Phase 2 run. Record the commit with the numbers in Final Results.

## Technical Specifications

### Files to Modify
- `src/pipecat_context_hub/services/retrieval/cross_encoder.py` - `_score` is the only place that builds the model's text
- `justfile` - benchmark recipe beside `benchmark-rerank`
- `tests/unit/test_retrieval.py` - extend `TestCrossEncoderReranker`; no existing test asserts the text sent
- `tests/conftest.py`, `tests/unit/test_config.py` - register the benchmark's variables and module
- Docs listed in Phase 3

### New Files to Create
- `src/pipecat_context_hub/services/retrieval/rerank_window.py` - window choice
- `tests/unit/test_rerank_window.py` - its tests
- `tests/benchmarks/test_rerank_window.py` - opt-in quality benchmark
- `tests/benchmarks/fixtures/rerank_window_queries.json` - handwritten and no-answer queries

### Architecture Decisions
- **Characters, not tokens.** This avoids tokenizing every candidate again. It also makes window 1 exactly today's text, so short chunks cannot regress.
- **One window per candidate.** Scoring every window and keeping the best would multiply inference by the window count.
- **A new helper for words.** `rerank.py:81` extracts only code-like symbols and `fts.py:639` only splits on spaces; neither counts distinct words.
- **Applies to every tool.** `search_docs`, `search_api`, `search_examples` and `get_code_snippet` all reach the reranker through `HybridRetriever._single_concept_search`. For multi-concept queries each concept is reranked on its own, so each picks its own window; when `limit` is below the number of concepts, the joined query picks one.
- **Metadata, not parsed text, for the prefix.** Retrieval then does not depend on how the ingesters format a chunk's header.

### Dependencies
- None.

### Integration Seams

| Seam | Writer (task) | Caller (task) | Contract |
|------|---------------|---------------|----------|
| `best_window` | Phase 1 | `CrossEncoderReranker._score` | Pure, never raises on any content or metadata, returns at most 1,000 characters |
| `best_window` patch point | Phase 1 | Phase 2 benchmark | `_score` looks the function up at call time, so patching `cross_encoder.best_window` swaps it |
| Pairs per candidate | Phase 1 | `test_rerank_settings.py` `_PairRecorder` | Exactly one |
| Rerank scores | Phase 1 `_score` | `evidence.py` `assemble_evidence` | Still a sigmoid in (0, 1); values can move across the confidence thresholds, and Phase 2 reports by how much |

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

All figures come from the Phase 2 run on the shipped code, against its own `content[:1000]` baseline.

- The three invariants hold in unit tests, and the mutation check fails without the change.
- Python `source`, Python `code` and TypeScript/JavaScript `code` comments past the cut: at least 80% in the top 5, each.
- Docs past the cut: top 5 not below the baseline by more than 2 points.
- Every before-the-cut set: at most 3 points lost at top 1 and at most 2 at top 5.
- Handwritten set: a net loss of at most 2 queries at top 10.
- No set, at top 1, 5 or 10 as limited above, has a significant loss (sign test, p < 0.05).
- `best_window` adds at most 50 ms per search at p95 across all candidates, the five-concept query included, and at most 50 ms per concept for 20 candidates at the largest indexed chunk size.
- `low_confidence` rates are reported for both arms, the no-answer set included; no limit is set before the first measurement.
- The Phase 2 figures are from the final `rerank_window.py` and `cross_encoder.py`.
- The full suite, `ruff` and `mypy` pass, and docs are updated.

<!-- reviewed: 2026-12-28 @ cba5f0185accf4a3255154c24e19b6df146bd919 -->

<!-- Everything below is the workspace: edits here do NOT invalidate the review marker. -->

## Progress

- [x] Phase 1: Select the window
- [x] Phase 2: Measure the shipped code
- [x] Phase 3: Docs and smoke test

## Findings

- **TypeScript/JavaScript sets (decided before any result).** Only 42 to 44 example chunks hold a unique comment past character 1,000, because 118 of 15,536 are longer than 1,500 characters. The `code` set therefore uses all it finds (at least 40), and a `source` TypeScript/JavaScript set of 100 was added under the same 80% target.
- **Phase 2 result: every limit passed.** Measured on be73636 (after the eighth review round and three runs of `/code-review`), with 73 repositories indexed and pipecat at 8ffe5512. On the default repositories alone, four of the ten sampled comment and sentence sets are too small and the run fails. Each cell is the first 1,000 characters -> the best window (queries gained/lost).

| Set | n | Top 1 | Top 5 | Top 10 | Low confidence |
|---|---|---|---|---|---|
| source python, past | 100 | 11% -> 84% (+74/-1) | 30% -> 98% (+68/-0) | 44% -> 98% (+54/-0) | 21% -> 1% |
| source python, before | 100 | 76% -> 73% (+0/-3) | 91% -> 91% (+0/-0) | 97% -> 97% (+0/-0) | 1% -> 1% |
| code python, past | 100 | 16% -> 81% (+67/-2) | 36% -> 94% (+59/-1) | 53% -> 99% (+46/-0) | 42% -> 4% |
| code python, before | 100 | 90% -> 89% (+1/-2) | 99% -> 99% (+0/-0) | 99% -> 99% (+0/-0) | 3% -> 3% |
| source ts/js, past | 100 | 17% -> 93% (+76/-0) | 35% -> 99% (+64/-0) | 45% -> 99% (+54/-0) | 54% -> 6% |
| source ts/js, before | 100 | 86% -> 84% (+0/-2) | 99% -> 98% (+0/-1) | 100% -> 100% (+0/-0) | 4% -> 4% |
| code ts/js, past | 42 | 2% -> 81% (+33/-0) | 12% -> 93% (+34/-0) | 21% -> 100% (+33/-0) | 33% -> 5% |
| code ts/js, before | 100 | 85% -> 85% (+0/-0) | 96% -> 96% (+0/-0) | 99% -> 99% (+0/-0) | 2% -> 2% |
| docs, past | 100 | 15% -> 86% (+71/-0) | 36% -> 99% (+63/-0) | 48% -> 100% (+52/-0) | 11% -> 0% |
| docs, before | 100 | 90% -> 90% (+0/-0) | 96% -> 97% (+1/-0) | 99% -> 99% (+0/-0) | 0% -> 0% |
| class name + late word, past | 100 | 20% -> 76% (+58/-2) | 63% -> 94% (+33/-2) | 91% -> 99% (+9/-1) | 4% -> 0% |
| question naming a method | 300 | 66% -> 66% (+2/-2) | 82% -> 82% (+0/-1) | 82% -> 82% (+0/-0) | 4% -> 4% |
| handwritten | 27 | 7% -> 19% (+3/-0) | 26% -> 33% (+2/-0) | 41% -> 41% (+1/-1) | 15% -> 15% |
| no answer (source, code, docs) | 36 | - | - | - | 100% -> 100% |

- **Small top-1 cost on queries that already worked.** Over the five before-the-cut sets, 7 of 500 queries moved from first to second or third and one moved up to first. In the top 5, one was gained and one lost; the top 10 did not change. No single set shows a significant loss, and pooled they stay just above the limit (sign test p = 0.07), so treat the cost as real. Python `source` lost 3 points, exactly its limit.
- **Paraphrases gain little:** handwritten top 10 stayed at 41% (one gained, one lost).
- **Low confidence** fell where the right result is now found and stayed at 100% for the no-answer questions.
- **Common words** alone move no windows, because they no longer count. While they did, they moved 0% to 3%.
- **Cost:** `best_window` took 0.4 ms per search at the median and 1.5 ms at p95, 2.5 and 2.8 ms for five concepts, and 44 and 45 ms for 20 candidates of 99,755 characters queried with that chunk's 60 most common words. Model time was 11.9 ms per pair before and 12.0 ms after, with 252 and 248 tokens.
- **Load:** no measurable slowdown. `benchmark-http-load` at 16 clients for 15 seconds a step ran eight times, alternating between 8aaee82 (`main`) and 839a6ad in balanced order (branch, main, main, branch, then the reverse). The first run is left out, because the load average reached 100 during it:

  | Code | Runs | Searches/s, median (range) | Server CPU per search | The same two, one search in four with five concepts |
  |---|---|---|---|---|
  | Before the change | 4 | 8.7 (6.7 to 10.8) | 1.03 s | 3.9 (2.9 to 5.3), 2.19 s |
  | With the change | 3 | 7.6 (6.3 to 11.0) | 1.05 s | 3.6 (3.1 to 4.8), 2.23 s |

  Other programs used one to five cores during these runs, so searches per second mostly shows how busy the machine was. CPU per search is the better comparison. In the quietest pair, `main` reached 10.0 and 9.5 and the branch 11.0 and 9.1. Two earlier pairs with `main` always first had the branch slower (3.8 to 6.9 against 6.8 to 12.2), as did `benchmark-rerank` at batch size 4 (237 and 262 ms against 204 and 200 ms).
- **Rerank time:** no difference when both texts alternate in one process. On the candidates of the load benchmark's 24 single searches the median was 189.8 ms before and 190.3 ms after (96 calls each). On the 10 queries of `benchmark-rerank` it was 175.0 and 177.9 ms at batch size 4 (70 calls each), and 299.0 and 297.4 ms at 32 (50 calls each). Only 4 of the 200 texts in those 10 queries differ, so the slower `benchmark-rerank` figures above came from the machine, not from the text.
- **MCP client:** 46 live checks pass on 839a6ad, installed as a separate tool and called over stdio by the MCP SDK's client: items 1 to 6, 10, 34 to 37 and 46 to 50, and the 30 ranking checks below. Items 34 to 37 and 46 to 48 ran one symbol each. All 46 passed again on e58aa05.
- **Smoke:** 30 live ranking checks (items 7 to 33d, 52, 61 and 67) pass on the working tree with the index refreshed on 2026-12-12. None that passed before fails; item 67 passes only with the change: `TTSService.append_to_audio_context` went from outside the top 10, with `low_confidence` true, to first, with `low_confidence` false. Repeated on 4ce0195 and on e58aa05 with the same result.

- **Mutation check:** passed on 233b494. With `content[:1000]` restored in `_score`, `test_scores_one_best_window_per_candidate` fails because the matching words are not in the scored text.

## Issues & Solutions

Found by the first review round and fixed in 1129374 and 5d06796:

- **Cut words (differs from the plan above).** A window edge could turn `watchdogs` into a match for `watchdog`, and a word longer than the 40-character overlap could be cut in both neighbouring windows. Only whole words count now, and a query word that crosses a multiple of 800 adds a window that starts at that word.
- **Docs label (differs from the plan above).** The plan labels docs windows with title and section. The vector index does not return those fields, so most docs windows had no label. They now use the page path, which both indexes return, without a re-index.
- **Letters that lowercase to ASCII.** A query of Kelvin signs matched the ASCII word `kkk`. Words are now found before lowercasing.
- **Benchmark.** It now runs the function that `cross_encoder` really uses, skips sampled text that would run as several searches, and fails if a refresh changes the index during the run.

Found by the second review round and fixed in 531115a and 15e7b37:

- **Lost windows.** The first version of the cut-word fix moved a window back to the cut word instead of adding one, so a window with more query words could be dropped. Both are scored now. No benchmark query changed rank.
- **Benchmark timing.** Time that overlapping calls share counts once, and the largest-chunk timing uses the function that ships.

Found by the third review round and fixed in 49b08c2 and 3abf501:

- **Labels.** A name that is not a string gave a different label depending on which index found the chunk, and a line break in a path split the label.
- **Tests.** The cut-word test accepted the wrong window. The largest-chunk timing used a query with few matches. The significance check covered ranks that this plan does not limit.

Found by the fourth review round and fixed in 929cd7a and ec6fd08:

- **Label values (differs from the plan above).** The plan skips names that are not strings. The vector index stores every value but `None` as text, so the label now does the same and then drops empty text. Both indexes give the same label for every kind of value tested.
- **Benchmark candidates.** Each arm searches for its own candidates, and with tied scores their order alone could move the target. The run now fails if the order differs.

Found by the fifth review round and fixed in da356bb and 233b494:

- **Benchmark scores.** The two arms shared scores for equal text. A batch's padding changes the last digits of a score, so a shared score could break a tie that the server keeps. Each arm now scores its own full batch. No query changed rank.
- **Test.** The Japanese fallback case searched for text that the chunk did not contain. The text is now in the chunk.
- **Sampled sets (differs from the plan above).** The plan asks for 100 queries in every set. The TypeScript/JavaScript `code` set past the cut accepts 40, and a `source` TypeScript/JavaScript set was added. Findings gives the reason.

Found by the sixth review round and fixed in 64c42a9:

- **Test.** The comparison with every fixed window counted words in the returned text, so a word cut by the window's edge could count as a match. It now counts whole words of the chunk.
- **Results.** The summary said that no query before the cut moved up. That is true only for first place, and it now gives the top 5 too.

Found by the seventh review round and fixed in 3f9d779 and b9bb384:

- **Short chunks (corrects the plan above).** The plan says that the score of a chunk of 1,000 characters or fewer cannot change. Only the text sent for it cannot. The model pads each batch to its longest text, so another candidate's new window can move the last digits of the score (seen: 1.21220e-05, a change in the seventh digit).
- **Sampled queries.** A dash on its own counted toward the six-word minimum. Four of the 942 queries were too short and were replaced. No other query changed rank.
- **Reranker model (differs from the plan above).** The plan says the benchmark uses the configured model. It always measures the default one, because the test setup removes `PIPECAT_HUB_*` settings and the limits were set for that model. The report now names it.
- **Docs.** `docs/reranking.md` did not say that words under three characters do not count.

Found by the eighth review round and fixed in b8b1565 and b0fc743:

- **Benchmark index.** The benchmark needs more than the default repositories, and nothing said so. The instructions and the failure message do now, and the report lists the commit of every indexed repository.
- **Medians.** The five-concept and largest-chunk timings had no median, and the single one used a rough formula. All three now give a median and p95.
- **Timing evidence.** The first check of rerank time used other queries than `benchmark-rerank`. It now covers both.
- **Smoke item 67.** It did not give the exact earlier rank, which was 17.

The label rule was also questioned, because `readme` chunks get none. No ingester writes that type, so nothing changed.

Found by `/code-review` after the eighth round and fixed in 57da4d0:

- **Accented words.** The word pattern split a word at each accented letter, so a query with "début" matched "but" and could move the window to an unrelated part. Accented Latin letters and combining accents now belong to the word, and only words of ASCII letters and digits count. Text without accents is handled as before: 6,000 random comparisons with the old pattern showed no difference.
- **A failed run.** The benchmark first missed the 50 ms limit on this fix, with 73 ms at p95 for the largest chunk. The machine was overloaded: timed alternately, the old pattern took 60.2 ms and the new one 61.8 ms. It passed with 44 ms once the load had dropped, with the same ranking table as before the fix.

Found by a second `/code-review` and fixed in e58aa05:

- **Words in the label (differs from the plan above).** The plan counts only the content of later windows. The class name in a query then counted for the start of a method but not for a later window whose label has it, so "TTSService reconnect" tied and the start was scored. A later window now counts its label too, and must also have a query word that the start lacks, so a label alone still never wins. For 60 queries of a class name and one word past the cut, the target was in the top 5 for 24 before and 52 after. The benchmark passed every limit. Its table changed for one query, which fell out of the top 10 in the Python `source` set before the cut. Smoke item 68 holds three live queries for this rule, frozen in `tests/fixtures/rerank_window/smoke_item_68.json`; the 30 checks above do not include them.

Found by a third `/code-review` and fixed in be73636:

- **Common words (differs from the plan above).** The plan counts every word of three letters or more. Once a later window counted its label, that label gave it the class and method of the query for free, and one "and" or "what" that the start lacked was enough to win. `KrispVivaFilter.filter` fell from first to tenth for "how does KrispVivaFilter filter work and what does it call". A fixed list of 55 common words, the one the benchmark already had, no longer counts. For 600 questions that name a method (three phrasings over one new random sample of 200 methods; two of the phrasings were first used after the fix), first place against the first 1,000 characters went from 11 gained and 41 lost to 8 gained and 9 lost. The benchmark passed every limit; no set changed by more than one query. Smoke item 69 holds two live queries, frozen in `tests/fixtures/rerank_window/smoke_item_69.json`. The live ranking checks (35 with items 68 and 69) and the MCP client checks (51) passed on this fix.

Added to the benchmark in 5759f37, because the last two bugs passed it:

- **Two sets that use the names in a window's label.** "class name + late word, past" pairs a class name with a word that only one of its chunks has, past the cut. Its limit is that of the other sets past the cut: 80% in the top 5. "question naming a method" asks 300 questions in three forms, one for each method. Its limit is a net loss of 2% at top 1 and at top 5.
- **They fail on the old code.** The first has 66% in the top 5 on 3645736, before the label fix. The second lost 14 of 300 first places on b409e98, before the common-word fix, with 6 allowed.
- **The question set was changed after its first run.** With methods over 1,000 characters and a 3% limit it missed that bug: 7 lost, 9 allowed. It now takes methods over 1,500 characters. A second sample, not used for the change, also lost 14 on b409e98 and 3 on the current code.
- **One timing limit failed in the run on 5759f37.** The largest chunk took 59.7 ms at p95, over the limit of 50, with a load average of 26 from other programs. Model time per pair had doubled for both texts, the unchanged one included. Every ranking limit passed. `src/` is the same as in be73636, which took 45 ms, so the timings under Findings are from be73636.

Also changed, but missing from Files to Modify: `tests/unit/test_repo_catalog.py`, whose list of `.lower()` calls counts the two in `rerank_window.py`.

Accepted, not fixed:

- **Names of other types.** A tuple as a name would give a different label in each index, because the keyword index returns it as a list. It cannot occur: the ingesters write only strings, and all 24,539 indexed `source` chunks hold a string or nothing.
- **The model reads at most 512 tokens.** Text with very many punctuation marks can pass that within 1,000 characters, so the end of a window can be cut off. Checking would mean tokenizing every candidate, which the plan rules out ("Characters, not tokens"). In a sample of 6,061 windows of indexed chunks, 68 (1.1%) were over 480 tokens, 63 of them example code. The first 1,000 characters had the same limit before this change.
- **An artificial chunk can pass 50 ms.** 20 chunks of 99,755 characters in which almost every word is a query word took about 100 ms. The limit is for the largest indexed chunk. The slowest indexed chunk found, queried with its own 60 most common words, takes about 45 ms for 20 candidates.

## Final Results

Measured on be73636, with pipecat 8ffe5512 indexed. The full table is under Findings. The load and rerank times are from before the accented-word, label and common-word fixes. The first adds about 3% to the time of choosing windows.

- Text past character 1,000: the right result is in the top 5 for 93% to 99% of queries, up from 12% to 36%.
- Text before it: 7 of 500 queries slipped from first place to second or third, and one moved up to first. One entered the top 5, one left it, and the top 10 did not change.
- Paraphrases: top 5 went from 26% to 33% of 27 questions; top 10 stayed at 41%.
- Cost: 1.5 ms per search at p95; rerank time did not change, and the server used the same CPU time per search within 2%.
- Every acceptance limit passed on be73636. The two sets added later passed too; one timing limit failed in that run, on a busy machine (Issues & Solutions).

## Promoted Decisions

- `docs/decisions/20261231-rerank-one-window.md`: Rerank one window of each chunk, chosen by word overlap
