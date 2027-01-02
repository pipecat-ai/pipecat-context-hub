"""Hybrid retrieval service combining vector and keyword search.

Implements the Retriever protocol with six MCP tool methods:
search_docs, get_doc, search_examples, get_example, get_code_snippet,
search_api.

Uses an IndexReader for data access, reranker for result merging, and
evidence module for citation/report assembly.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Iterable
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast

if TYPE_CHECKING:
    from pipecat_context_hub.services.embedding import EmbeddingService

from pipecat_context_hub.services.retrieval.cross_encoder import CrossEncoderReranker
from pipecat_context_hub.services.retrieval.evidence import (
    assemble_evidence,
    build_citation,
    build_single_item_evidence,
)
from pipecat_context_hub.services.retrieval.decompose import decompose_query
from pipecat_context_hub.services.retrieval.example_file import (
    Excerpt,
    ExampleText,
    fit_example,
    fit_text,
    text_space,
)
from pipecat_context_hub.services.retrieval.rerank import rerank
from pipecat_context_hub.shared.code_chunks import join_chunks
from pipecat_context_hub.shared.config import ChunkingConfig
from pipecat_context_hub.shared.index_lock import RefreshInProgressError
from pipecat_context_hub.shared.index_metadata import rebuild_command
from pipecat_context_hub.shared.interfaces import IndexReader
from pipecat_context_hub.shared.markdown import extract_section, heading_titles
from pipecat_context_hub.shared.types import (
    ApiHit,
    ChunkedRecord,
    Citation,
    CodeSnippet,
    DocHit,
    ExampleFile,
    ExampleHit,
    GetCodeSnippetInput,
    GetCodeSnippetOutput,
    GetDocInput,
    GetDocOutput,
    GetExampleInput,
    GetExampleOutput,
    IndexQuery,
    IndexResult,
    SearchApiInput,
    SearchApiOutput,
    SearchDocsInput,
    SearchDocsOutput,
    SearchExamplesInput,
    SearchExamplesOutput,
    TaxonomyEntry,
    UnknownItem,
)

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

_VersionCompat = Literal["compatible", "newer_required", "older_targeted", "unknown"]

# Number of candidate results to fetch for code snippet lookups.
_DEFAULT_SNIPPET_CANDIDATES = 5

# Floor on the per-backend candidate pool fed to RRF and the cross-encoder.
# Equal to the largest ``limit`` a tool accepts, so ranking is the same for
# every ``limit`` and a smaller one only truncates it. Fetching exactly
# ``limit`` candidates let a bare-identifier query lose its definition to
# files that merely mention the name (``PipecatClientProvider`` was absent at
# limit<=15 and rank 1 at limit>=20).
_MIN_CANDIDATES = 50

# The most that ``IndexQuery`` allows. No indexed file has as many, so an answer with this
# many records counts as incomplete.
_MAX_FILE_CHUNKS = 2000
# How the ingester cuts example code: no setting changes these defaults.
_CHUNKING = ChunkingConfig()


def _candidate_limit(limit: int) -> int:
    """Candidates to request from each backend for a caller-visible ``limit``."""
    return max(limit, _MIN_CANDIDATES)


def _area_path_prefix(area: str) -> str:
    """Turn a ``search_docs`` ``area`` into the path prefix the index filters on.

    Doc paths are stored with a leading slash (``/api-reference/...``, from
    ``urlparse(source_url).path``), so the area gets one. A directory area also
    gets a trailing slash so it matches whole path segments: ``pipecat`` must
    not pull in ``/pipecat-cloud/...``. An area that names a page (ends in
    ``.md``) is kept as given.
    """
    path = area if area.startswith("/") else f"/{area}"
    if path.endswith(".md"):
        return path
    return path.rstrip("/") + "/"


async def _gather_all(awaitables: Iterable[Awaitable[_T]]) -> list[_T]:
    """``asyncio.gather`` that waits for every child before raising the first error.

    Plain ``gather`` raises while the other children still run, which would end
    the search (and free its slot) while their threads are still working.
    """
    results = await asyncio.gather(*awaitables, return_exceptions=True)
    values: list[_T] = []
    for result in results:
        if isinstance(result, BaseException):
            raise result
        values.append(result)
    return values


class HybridRetriever:
    """Hybrid retrieval service implementing the Retriever protocol.

    Combines vector and keyword search via reciprocal rank fusion,
    applies code-intent heuristics, and assembles evidence reports.
    """

    def __init__(
        self,
        index_reader: IndexReader,
        embedding_service: EmbeddingService | None = None,
        rrf_k: int = 60,
        vector_weight: float = 0.6,
        keyword_weight: float = 0.4,
        cross_encoder: CrossEncoderReranker | None = None,
    ) -> None:
        self._index = index_reader
        self._embedding = embedding_service
        self._rrf_k = rrf_k
        self._vector_weight = vector_weight
        self._keyword_weight = keyword_weight
        self._cross_encoder = cross_encoder
        self.deprecation_map: Any = None  # Set externally after refresh
        self._deprecation_map_path: Any = None
        logger.debug(
            "HybridRetriever init: rrf_k=%d vector_weight=%.2f keyword_weight=%.2f cross_encoder=%s",
            rrf_k,
            vector_weight,
            keyword_weight,
            "enabled" if cross_encoder and cross_encoder.enabled else "disabled",
        )

    async def _hybrid_search(
        self,
        query_text: str,
        filters: dict[str, Any],
        limit: int,
        pipecat_version: str | None = None,
        index: IndexReader | None = None,
    ) -> tuple[list[IndexResult], dict[str, str]]:
        """Run both vector and keyword search, merge with reranking.

        If the query contains multiple concepts (delimited by `` + ``
        or `` & ``), runs per-concept searches and interleaves results
        for balanced coverage.

        *index* is the snapshot of a search that calls this more than once.

        Returns (results, version_compatibility_map).
        """
        index = index or self._index.snapshot()
        concepts = decompose_query(query_text)
        if concepts is not None:
            return await self._multi_concept_search(
                index, concepts, filters, limit, pipecat_version=pipecat_version
            )
        return await self._single_concept_search(
            index, query_text, filters, limit, pipecat_version=pipecat_version
        )

    async def _single_concept_search(
        self,
        index: IndexReader,
        query_text: str,
        filters: dict[str, Any],
        limit: int,
        pipecat_version: str | None = None,
    ) -> tuple[list[IndexResult], dict[str, str]]:
        """Run vector + keyword search for a single query, merge with RRF.

        Returns (results, version_compatibility_map).
        """
        query_embedding: list[float] | None = None
        if self._embedding is not None:
            query_embedding = await asyncio.to_thread(self._embedding.embed_query, query_text)

        query = IndexQuery(
            query_text=query_text,
            query_embedding=query_embedding,
            filters=filters,
            limit=_candidate_limit(limit),
        )

        logger.debug(
            "Single-concept search: query=%r filters=%r limit=%d", query_text, filters, limit
        )

        vector_results, keyword_results = await _gather_all(
            [index.vector_search(query), index.keyword_search(query)]
        )

        logger.debug(
            "Raw results: vector=%d keyword=%d",
            len(vector_results),
            len(keyword_results),
        )

        if not vector_results and not keyword_results:
            return [], {}

        reranked, compat_map = rerank(
            vector_results=vector_results,
            keyword_results=keyword_results,
            query=query_text,
            rrf_k=self._rrf_k,
            filters=filters,
            pipecat_version=pipecat_version,
        )

        # Optional cross-encoder reranking (async, runs in thread)
        if self._cross_encoder and self._cross_encoder.enabled:
            reranked = await self._cross_encoder.rerank(reranked, query_text)
            # Prune compat_map to only keys still in reranked results
            surviving_ids = {r.chunk.chunk_id for r in reranked}
            compat_map = {k: v for k, v in compat_map.items() if k in surviving_ids}

        return reranked[:limit], compat_map

    async def _multi_concept_search(
        self,
        index: IndexReader,
        concepts: list[str],
        filters: dict[str, Any],
        limit: int,
        pipecat_version: str | None = None,
    ) -> tuple[list[IndexResult], dict[str, str]]:
        """Run per-concept searches and interleave for balanced coverage.

        Returns (results, merged_compat_map) — compat maps from all
        sub-queries are merged.
        """
        n = len(concepts)

        # When the requested limit is smaller than the concept count,
        # per-concept searches would over-fetch.  Fall back to a single
        # search using the full (joined) query.
        if limit < n:
            return await self._single_concept_search(
                index,
                " ".join(concepts),
                filters,
                limit,
                pipecat_version=pipecat_version,
            )

        per_concept = -(-limit // n)  # ceiling division

        logger.debug(
            "Multi-concept search: concepts=%r per_concept=%d limit=%d",
            concepts,
            per_concept,
            limit,
        )

        raw_results = await _gather_all(
            self._single_concept_search(
                index, c, filters, per_concept, pipecat_version=pipecat_version
            )
            for c in concepts
        )
        concept_results = [r for r, _ in raw_results]
        merged_compat: dict[str, str] = {}
        for _, cm in raw_results:
            merged_compat.update(cm)

        # Round-robin interleave with deduplication
        merged: list[IndexResult] = []
        seen_ids: set[str] = set()
        max_len = max((len(r) for r in concept_results), default=0)

        for i in range(max_len):
            for results in concept_results:
                if i < len(results):
                    cid = results[i].chunk.chunk_id
                    if cid not in seen_ids:
                        seen_ids.add(cid)
                        merged.append(results[i])
                        if len(merged) >= limit:
                            return merged, merged_compat

        return merged[:limit], merged_compat

    # -----------------------------------------------------------------
    # search_docs
    # -----------------------------------------------------------------

    async def search_docs(self, input: SearchDocsInput) -> SearchDocsOutput:
        """Search documentation with hybrid retrieval."""
        filters: dict[str, Any] = {"content_type": "doc"}
        if input.area:
            filters["path"] = _area_path_prefix(input.area)

        # Version scoring not applicable to docs — docs are version-agnostic
        # (single docs site, no versioned variants).
        results, _ = await self._hybrid_search(input.query, filters, input.limit)
        evidence = assemble_evidence(input.query, results, filters)

        hits: list[DocHit] = []
        for r in results:
            citation = build_citation(r)
            hits.append(
                DocHit(
                    doc_id=r.chunk.chunk_id,
                    title=r.chunk.metadata.get("title", r.chunk.path),
                    section=r.chunk.metadata.get("section"),
                    snippet=r.chunk.content[:300],
                    citation=citation,
                    score=r.score,
                )
            )

        logger.debug("search_docs: query=%r hits=%d", input.query, len(hits))
        return SearchDocsOutput(hits=hits, evidence=evidence)

    # -----------------------------------------------------------------
    # get_doc
    # -----------------------------------------------------------------

    async def get_doc(self, input: GetDocInput) -> GetDocOutput:
        """Get a specific document by ID or path (direct lookup)."""
        lookup_key = input.doc_id or input.path or ""

        if input.doc_id is not None and input.doc_id.strip():
            # Direct chunk_id lookup
            filters: dict[str, Any] = {"chunk_id": input.doc_id}
            query = IndexQuery(
                query_text=input.doc_id,
                filters=filters,
                limit=1,
            )
            results = await self._index.keyword_search(query)
        elif input.path is not None:
            # Path-based lookup: get ALL chunks for this path and concatenate
            # into a full page. Use a high limit to capture multi-chunk pages.
            lookup_key = input.path
            filters = {"content_type": "doc", "path": input.path}
            query = IndexQuery(
                query_text="",
                filters=filters,
                filter_only=True,
                limit=200,
            )
            results = await self._index.keyword_search(query)
            # Filter to exact path match (not prefix) to avoid pulling
            # chunks from sibling pages like /transports-overview
            results = [r for r in results if r.chunk.path == input.path]
        else:
            results = []

        result = results[0] if results else None
        evidence = build_single_item_evidence(result, lookup_key, "document")

        if result is None:
            logger.debug("get_doc: %r not found", lookup_key)
            return GetDocOutput(
                doc_id=lookup_key,
                title="Not Found",
                content="",
                source_url="",
                indexed_at=_epoch(),
                sections=[],
                evidence=evidence,
            )

        # For path-based lookups, concatenate all chunks into the full page, without the
        # start that a chunk repeats of the one before it. An index made before that was
        # counted has no number, and shows it twice.
        if input.path is not None and len(results) > 1:
            content = "\n\n".join(
                r.chunk.content[r.chunk.metadata.get("repeated_chars", 0) :] for r in results
            )
        else:
            content = result.chunk.content

        chunk = result.chunk

        # Derive the section list from the page's own markdown headings. The doc
        # ingester does not persist a "sections" metadata key, so this field was
        # always empty; parsing the assembled content keeps `sections` in lockstep
        # with what `--section` (`extract_section`) can actually extract — every
        # listed title round-trips. Fall back to persisted metadata only if a
        # future ingester supplies it and the content carries no headings.
        sections = heading_titles(content)
        if not sections:
            seen: set[str] = set()
            for r in results:
                for s in r.chunk.metadata.get("sections", []):
                    if s not in seen:
                        seen.add(s)
                        sections.append(s)

        # If a specific section was requested, try to extract it. Computed after
        # `sections` so the response still advertises the full table of contents.
        if input.section:
            section_content = extract_section(content, input.section)
            if section_content:
                content = section_content

        logger.debug("get_doc: %r found, sections=%d", lookup_key, len(sections))
        return GetDocOutput(
            doc_id=chunk.chunk_id,
            title=chunk.metadata.get("title", chunk.path),
            content=content,
            source_url=chunk.source_url,
            indexed_at=chunk.indexed_at,
            sections=sections,
            evidence=evidence,
        )

    # -----------------------------------------------------------------
    # search_examples
    # -----------------------------------------------------------------

    async def search_examples(self, input: SearchExamplesInput) -> SearchExamplesOutput:
        """Search code examples with hybrid retrieval."""
        filters: dict[str, Any] = {"content_type": "code"}
        if input.repo:
            filters["repo"] = input.repo
        if input.language:
            filters["language"] = input.language
        if input.domain:
            filters["domain"] = input.domain
        if input.tags:
            filters["capability_tags"] = input.tags
        if input.foundational_class:
            filters["foundational_class"] = input.foundational_class
        if input.execution_mode:
            filters["execution_mode"] = input.execution_mode

        # Over-fetch when version_filter is active so filtering doesn't
        # silently return fewer results than limit.
        fetch_limit = min(input.limit * 3, 50) if input.version_filter else input.limit
        results, compat_map = await self._hybrid_search(
            input.query,
            filters,
            fetch_limit,
            pipecat_version=input.pipecat_version,
        )

        # Apply version_filter if requested
        if input.version_filter == "compatible_only" and compat_map:
            results = [
                r
                for r in results
                if compat_map.get(r.chunk.chunk_id) in ("compatible", "older_targeted", "unknown")
            ]
        results = results[: input.limit]

        evidence = assemble_evidence(input.query, results, filters)

        hits: list[ExampleHit] = []
        for r in results:
            citation = build_citation(r)
            cap_tags: list[str] = r.chunk.metadata.get("capability_tags", [])
            key_files: list[str] = r.chunk.metadata.get("key_files", [])
            compat = cast(_VersionCompat | None, compat_map.get(r.chunk.chunk_id))
            hits.append(
                ExampleHit(
                    example_id=r.chunk.chunk_id,
                    summary=r.chunk.content[:200],
                    foundational_class=r.chunk.metadata.get("foundational_class"),
                    capability_tags=cap_tags,
                    key_files=key_files,
                    repo=r.chunk.repo or "",
                    path=r.chunk.path,
                    commit_sha=r.chunk.commit_sha,
                    pipecat_version_pin=r.chunk.metadata.get("pipecat_version_pin"),
                    version_compatibility=compat,
                    citation=citation,
                    score=r.score,
                )
            )

        logger.debug("search_examples: query=%r hits=%d", input.query, len(hits))
        return SearchExamplesOutput(hits=hits, evidence=evidence)

    # -----------------------------------------------------------------
    # get_example
    # -----------------------------------------------------------------

    async def get_example(self, input: GetExampleInput) -> GetExampleOutput:
        """Get the source file that an example ID belongs to (direct lookup).

        The index holds chunks, so the file is rebuilt from them. An answer that does not
        hold all of it says so in ``scope``.
        """
        index = self._index.snapshot()  # both reads must come from one index
        results = await index.keyword_search(
            IndexQuery(query_text=input.example_id, filters={"chunk_id": input.example_id}, limit=1)
        )
        if not results:
            logger.debug("get_example: example_id=%r not found", input.example_id)
            return GetExampleOutput(
                example_id=input.example_id,
                metadata=_empty_taxonomy(input.example_id),
                files=[],
                citation=_empty_citation(),
                evidence=build_single_item_evidence(None, input.example_id, "example"),
            )

        result = results[0]
        records = await _file_records(index, result.chunk)
        # Rebuilding a large file takes up to half a second, which must not stop other calls.
        return await asyncio.to_thread(_example_answer, input, result, records, self._index)

    # -----------------------------------------------------------------
    # get_code_snippet
    # -----------------------------------------------------------------

    async def get_code_snippet(self, input: GetCodeSnippetInput) -> GetCodeSnippetOutput:
        """Get code snippets by symbol, intent, or path+line_start."""
        filters: dict[str, Any] = {}
        results: list[IndexResult] = []
        compat_map: dict[str, str] = {}

        # Determine query text and content_type based on lookup mode.
        # Symbol lookups target framework source (content_type="source")
        # where class/method definitions are AST-indexed.
        # Intent and path lookups target example code (content_type="code").
        if input.symbol:
            query_text = input.symbol
            base_filters: dict[str, Any] = {
                "content_type": input.content_type or "source",
            }
            if input.path is not None:
                base_filters["path"] = input.path
            if input.module:
                base_filters["module_path"] = input.module
            if input.class_name:
                base_filters["class_name"] = input.class_name

            # Filter cascade: class_name → method_name → unstructured fallback.
            # Tries exact metadata filters first for precise symbol matches,
            # then relaxes progressively.  When the caller already supplied
            # class_name, skip the first cascade step (it would be redundant)
            # and the caller's class_name carries through all subsequent steps
            # (scoping method and unstructured searches to that class).
            cascade_steps: list[dict[str, str]] = []
            if not input.class_name:
                cascade_steps.append({"class_name": input.symbol})
            cascade_steps.append({"method_name": input.symbol})
            cascade_steps.append({})

            index = self._index.snapshot()
            cascade_filters: dict[str, Any] = base_filters
            for extra_filter in cascade_steps:
                cascade_filters = {**base_filters, **extra_filter}
                results, compat_map = await self._hybrid_search(
                    query_text,
                    cascade_filters,
                    _DEFAULT_SNIPPET_CANDIDATES,
                    pipecat_version=input.pipecat_version,
                    index=index,
                )
                if results:
                    break
            filters = cascade_filters
        elif input.intent:
            query_text = input.intent
            filters["content_type"] = input.content_type or "code"
            # path narrows intent search to a specific file
            if input.path is not None:
                filters["path"] = input.path
        elif input.path is not None and input.line_start is not None:
            query_text = input.path
            filters["content_type"] = input.content_type or "code"
            filters["path"] = input.path
            # line_start/line_end are applied as post-filters below, not
            # passed to index backends which don't support numeric ranges.
        else:
            # Should not happen due to model_validator, but be safe
            query_text = ""

        if not input.symbol:
            results, compat_map = await self._hybrid_search(
                query_text,
                filters,
                _DEFAULT_SNIPPET_CANDIDATES,
                pipecat_version=input.pipecat_version,
            )
        evidence = assemble_evidence(query_text, results, filters)

        snippets: list[CodeSnippet] = []
        for r in results:
            citation = build_citation(r)
            content = r.chunk.content
            all_lines = content.splitlines()

            # Derive line range from stored metadata
            chunk_line_start: int = r.chunk.metadata.get("line_start", 1)
            chunk_line_end: int = r.chunk.metadata.get(
                "line_end", chunk_line_start + len(all_lines) - 1
            )

            # When path+line_start lookup was requested, extract the
            # requested sub-range from within this chunk.
            line_sliced = False
            if input.path is not None and input.line_start is not None:
                req_start = input.line_start
                req_end = input.line_end or (req_start + input.max_lines - 1)
                # Skip this chunk entirely if the requested range
                # does not overlap with the chunk's line range.
                if req_end < chunk_line_start or req_start > chunk_line_end:
                    continue
                # Compute offsets relative to chunk start
                offset_start = max(0, req_start - chunk_line_start)
                offset_end = min(len(all_lines), req_end - chunk_line_start + 1)
                new_lines = all_lines[offset_start:offset_end]
                # Mark as sliced only when the user explicitly narrowed
                # the range via line_end, or when line_start cuts into
                # the chunk (offset_start > 0). When the narrowing comes
                # solely from max_lines (no line_end, line_start at chunk
                # start), enrichment should be preserved.
                if len(new_lines) < len(all_lines) and (
                    input.line_end is not None or offset_start > 0
                ):
                    line_sliced = True
                all_lines = new_lines
                chunk_line_start = max(req_start, chunk_line_start)
                chunk_line_end = chunk_line_start + len(all_lines) - 1
                content = "\n".join(all_lines)

            # Respect max_lines (enrichment still applies — the metadata
            # describes the full method, helping agents decide whether to
            # re-fetch with a larger max_lines).
            if len(all_lines) > input.max_lines:
                all_lines = all_lines[: input.max_lines]
                content = "\n".join(all_lines)
                chunk_line_end = chunk_line_start + len(all_lines) - 1

            # -- Enrich from call-graph metadata --
            # Skip enrichment for:
            # - path+line_start slicing: arbitrary line range, metadata may
            #   not apply to the requested sub-range.
            # - module_overview chunks: imports include stdlib/third-party,
            #   not just pipecat-internal.
            # Keep enrichment for max_lines truncation: metadata describes
            # the whole method and helps agents decide if more context is needed.
            chunk_type = r.chunk.metadata.get("chunk_type", "")
            if line_sliced or chunk_type == "module_overview":
                imports_raw: list[str] = []
                companion: list[str] = []
                related_types: list[str] = []
                expectations: list[str] = []
            else:
                imports_raw = _parse_metadata_list(r.chunk.metadata, "imports")
                calls_raw = _parse_metadata_list(r.chunk.metadata, "calls")
                related_types = _parse_metadata_list(r.chunk.metadata, "related_types")
                class_name = r.chunk.metadata.get("class_name", "")
                companion = [
                    f"{class_name}.{c}"
                    if class_name and "." not in c and not c.startswith("super()")
                    else c
                    for c in calls_raw
                ]

                yields_raw = _parse_metadata_list(r.chunk.metadata, "yields")
                base_classes = _parse_metadata_list(r.chunk.metadata, "base_classes")
                expectations = []
                if yields_raw:
                    expectations.append(f"Yields: {', '.join(yields_raw)}")
                if base_classes:
                    expectations.append(f"Implements: {', '.join(base_classes)}")

            snippets.append(
                CodeSnippet(
                    content=content,
                    path=r.chunk.path,
                    line_start=chunk_line_start,
                    line_end=chunk_line_end,
                    language=r.chunk.metadata.get("language"),
                    pipecat_version_pin=r.chunk.metadata.get("pipecat_version_pin"),
                    version_compatibility=cast(
                        _VersionCompat | None, compat_map.get(r.chunk.chunk_id)
                    ),
                    citation=citation,
                    dependency_notes=imports_raw,
                    companion_snippets=companion,
                    # Metadata key is "related_types"; enriched output field is
                    # "related_type_defs" (same pattern as calls → companion_snippets).
                    related_type_defs=related_types,
                    interface_expectations=expectations,
                )
            )

        logger.debug("get_code_snippet: query=%r snippets=%d", query_text, len(snippets))
        return GetCodeSnippetOutput(snippets=snippets, evidence=evidence)

    # -----------------------------------------------------------------
    # search_api
    # -----------------------------------------------------------------

    async def search_api(self, input: SearchApiInput) -> SearchApiOutput:
        """Search framework API source with hybrid retrieval."""
        filters: dict[str, Any] = {"content_type": "source"}
        if input.module:
            filters["module_path"] = input.module
        if input.class_name:
            filters["class_name"] = input.class_name
        if input.chunk_type:
            filters["chunk_type"] = input.chunk_type
        if input.is_dataclass is not None:
            filters["is_dataclass"] = input.is_dataclass
        if input.yields:
            filters["yields"] = input.yields
        if input.calls:
            filters["calls"] = input.calls

        # Over-fetch when version_filter is active so filtering doesn't
        # silently return fewer results than limit.
        fetch_limit = min(input.limit * 3, 50) if input.version_filter else input.limit
        results, compat_map = await self._hybrid_search(
            input.query,
            filters,
            fetch_limit,
            pipecat_version=input.pipecat_version,
        )

        # Apply version_filter if requested
        if input.version_filter == "compatible_only" and compat_map:
            results = [
                r
                for r in results
                if compat_map.get(r.chunk.chunk_id) in ("compatible", "older_targeted", "unknown")
            ]
        results = results[: input.limit]

        evidence = assemble_evidence(input.query, results, filters)

        hits: list[ApiHit] = []
        for r in results:
            citation = build_citation(r)
            base_classes_raw = _parse_metadata_list(r.chunk.metadata, "base_classes")
            imports_raw = _parse_metadata_list(r.chunk.metadata, "imports")
            yields_raw = _parse_metadata_list(r.chunk.metadata, "yields")
            calls_raw = _parse_metadata_list(r.chunk.metadata, "calls")
            related_types_raw = _parse_metadata_list(r.chunk.metadata, "related_types")
            hits.append(
                ApiHit(
                    chunk_id=r.chunk.chunk_id,
                    module_path=r.chunk.metadata.get("module_path", ""),
                    class_name=r.chunk.metadata.get("class_name") or None,
                    method_name=r.chunk.metadata.get("method_name") or None,
                    base_classes=base_classes_raw,
                    chunk_type=r.chunk.metadata.get("chunk_type", "unknown"),
                    snippet=r.chunk.content[:500],
                    method_signature=r.chunk.metadata.get("method_signature") or None,
                    is_dataclass=bool(r.chunk.metadata.get("is_dataclass", False)),
                    imports=imports_raw,
                    yields=yields_raw,
                    calls=calls_raw,
                    related_types=related_types_raw,
                    pipecat_version_pin=r.chunk.metadata.get("pipecat_version_pin"),
                    version_compatibility=cast(
                        _VersionCompat | None, compat_map.get(r.chunk.chunk_id)
                    ),
                    citation=citation,
                    score=r.score,
                )
            )

        logger.debug("search_api: query=%r hits=%d", input.query, len(hits))
        return SearchApiOutput(hits=hits, evidence=evidence)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _parse_metadata_list(metadata: dict[str, Any], key: str) -> list[str]:
    """Extract a list-of-strings field from chunk metadata.

    Handles three storage formats:
    - Native list (in-memory / mock): returned as-is.
    - JSON-encoded string (ChromaDB): decoded via json.loads.
    - Malformed / missing: returns [].
    """
    raw = metadata.get(key, [])
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            logger.warning("Malformed metadata for key %r: could not parse JSON", key)
            return []
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, str)]


def _epoch() -> datetime:
    """Return UTC epoch datetime for placeholder values."""
    return datetime(1970, 1, 1, tzinfo=timezone.utc)


def _example_answer(
    input: GetExampleInput,
    result: IndexResult,
    records: list[ChunkedRecord] | None,
    index: IndexReader,
) -> GetExampleOutput:
    """The answer for *result*, whose file has the chunks *records*. It reads *index* only to
    say what would build that again."""
    chunk = result.chunk
    pieces, matched, problem = _file_pieces(chunk, records, index)
    # Postgres holds a space for NUL. SQLite can hold the NUL: in example code that was indexed
    # before `_cut_code` replaced it, and in other records. Such chunks prove their file only
    # as they are stored, so it is replaced here and not before.
    chunk = chunk.model_copy(update={"content": chunk.content.replace("\0", " ")})
    if pieces is not None:
        pieces = [piece.replace("\0", " ") for piece in pieces]
    gap = None
    if pieces is None:
        if input.line_start is not None:
            problem += " So line_start was ignored."
        gap = UnknownItem(question=f"The whole file {fit_text(chunk.path)}", reason=problem)

    def short(key: str) -> str | None:
        value = chunk.metadata.get(key)
        return fit_text(value) if value else value

    # The size limit holds only if every field that `fit_example` does not cut is short: cut
    # here, an ID of at most 256 characters, or a repo and commit of GitHub. The path and the
    # URL are never cut, because then they would name another file.
    names = [
        chunk.metadata.get(key, []) for key in ("key_files", "capability_tags", "detected_symbols")
    ]

    def answer(text: ExampleText) -> GetExampleOutput:
        key_files, capability_tags, detected_symbols = text.names
        citation = build_citation(result).model_copy(
            update={"line_range": text.matched_lines, "section": short("section")}
        )
        return GetExampleOutput(
            example_id=chunk.chunk_id,
            metadata=TaxonomyEntry(
                example_id=chunk.chunk_id,
                repo=chunk.repo or "",
                path=chunk.path,
                foundational_class=short("foundational_class"),
                key_files=key_files,
                summary=chunk.content[:200],
                readme_content=text.readme,
                commit_sha=chunk.commit_sha,
                indexed_at=chunk.indexed_at,
            ),
            files=[
                # Always the chunk's own path, so that the text is never mislabelled.
                ExampleFile(
                    path=chunk.path,
                    content=text.file.content,
                    language=short("language"),
                    scope=text.file.scope,
                    line_start=text.file.line_start,
                    line_end=text.file.line_end,
                    total_lines=text.file.total_lines,
                    line_truncated=text.file.line_truncated,
                )
            ],
            citation=citation,
            capability_tags=capability_tags,
            readme_truncated=text.readme_truncated,
            detected_symbols=detected_symbols,
            evidence=build_single_item_evidence(
                result, input.example_id, "example", citation=citation, gap=gap
            ),
        )

    # Everything that is never cut, to know how much is left for the rest.
    frame = answer(ExampleText(Excerpt("", "chunk"), None, None, False, [[] for _ in names]))
    text = fit_example(
        pieces,
        matched,
        chunk.content,
        line_start=input.line_start,
        readme=chunk.metadata.get("readme_content") if input.include_readme else None,
        space=text_space(len(json.dumps(frame.model_dump(mode="json")))),
        names=names,
    )
    if gap is not None and text.file.chunk_cut:
        gap.reason += " The chunk was cut to fit."
    logger.debug("get_example: example_id=%r scope=%s", input.example_id, text.file.scope)
    return answer(text)


async def _file_records(index: IndexReader, chunk: ChunkedRecord) -> list[ChunkedRecord] | None:
    """All records of the file of *chunk*, or None if it is not example code.

    Raises ``RefreshInProgressError`` if the index has changed since *chunk* was read.
    """
    if chunk.content_type != "code":
        return None
    limit = _MAX_FILE_CHUNKS
    query = IndexQuery(
        query_text="",
        filters={"content_type": "code", "source_url": chunk.source_url},
        filter_only=True,
        limit=limit,
    )
    records = [result.chunk for result in await index.keyword_search(query)]
    again = next((record for record in records if record.chunk_id == chunk.chunk_id), None)
    gone = again is None and len(records) < limit
    if gone or (again is not None and _stored(again) != _stored(chunk)):
        # The CLI reads SQLite without a snapshot that would notice a refresh. These records
        # are of one state, and *chunk* must be one of them. Its ID is not enough: a refresh
        # at the same commit gives it again. Its time of indexing is a new one.
        raise RefreshInProgressError()
    return records


def _stored(record: ChunkedRecord) -> ChunkedRecord:
    """*record* without its metadata, which the two reads of a file return differently."""
    return record.model_copy(update={"metadata": {}})


def _file_pieces(
    chunk: ChunkedRecord, records: list[ChunkedRecord] | None, index: IndexReader
) -> tuple[list[str] | None, int, str]:
    """The file of *chunk* in pieces without overlap, and which of them is *chunk*'s.

    Without the pieces, why there are none. An index that was cut by another version of the
    chunker is such a case, and it stays useful.
    """
    if records is None:
        return None, 0, "This record is not example code, so only its indexed chunk is returned."
    places = {record.metadata.get("chunk_index"): record for record in records}
    ordered = [places[i] for i in range(len(records)) if i in places]
    matched = next((i for i, r in enumerate(ordered) if r.chunk_id == chunk.chunk_id), None)
    pieces = None
    if len(records) < _MAX_FILE_CHUNKS and len(ordered) == len(records) and matched is not None:
        pieces = join_chunks(
            [record.content for record in ordered],
            max_tokens=_CHUNKING.code_max_tokens,
            overlap_tokens=_CHUNKING.code_overlap_tokens,
            prefer_boundaries=_CHUNKING.code_prefer_function_boundaries,
        )
    if pieces is None or matched is None:
        logger.warning(
            "get_example: could not rebuild %s from its %d chunks", chunk.source_url, len(records)
        )
        return (
            None,
            0,
            "The file could not be rebuilt from its chunks in the index, so only the matched "
            f"chunk is returned. `{rebuild_command(index)}` rebuilds the index.",
        )
    return pieces, matched, ""


def _empty_citation() -> Citation:
    """Return a placeholder citation for not-found items."""
    return Citation(
        source_url="",
        repo=None,
        path="",
        commit_sha=None,
        indexed_at=_epoch(),
    )


def _empty_taxonomy(example_id: str) -> TaxonomyEntry:
    """Return a placeholder taxonomy entry for not-found items."""
    return TaxonomyEntry(
        example_id=example_id,
        repo="",
        path="",
    )
