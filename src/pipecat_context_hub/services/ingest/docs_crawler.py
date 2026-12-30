"""Docs ingester for docs.pipecat.ai via llms-full.txt.

Fetches the pre-rendered llms-full.txt file (all documentation pages as
concatenated markdown), splits into per-page sections, cleans Mintlify
XML-like tags, chunks respecting token limits, and writes ChunkedRecord
objects via an IndexWriter.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx

from pipecat_context_hub.shared.config import ChunkingConfig, SourceConfig
from pipecat_context_hub.shared.interfaces import FatalIndexError, IndexWriter
from pipecat_context_hub.shared.markdown import fenced_ranges, inside_fence
from pipecat_context_hub.shared.types import ChunkedRecord, IngestResult

logger = logging.getLogger(__name__)

# Rough approximation: 1 token ≈ 4 characters for English text.
_CHARS_PER_TOKEN = 4
_MAX_LLMS_TXT_BYTES = 20 * 1024 * 1024

# ---------------------------------------------------------------------------
# Mintlify tag handling
# ---------------------------------------------------------------------------

_ADMONITION_TAGS: frozenset[str] = frozenset({"Note", "Warning", "Tip", "Info"})

_STRIP_TAGS: frozenset[str] = frozenset(
    {
        "ParamField",
        "Card",
        "CardGroup",
        "Steps",
        "Step",
        "Tabs",
        "Tab",
        "Accordion",
        "AccordionGroup",
        "CodeGroup",
        "Frame",
        "Expandable",
        "ResponseField",
        "Icon",
    }
)

_FIELD_TAGS: frozenset[str] = frozenset({"ParamField", "ResponseField"})
_FIELD_NAME_ATTRIBUTES = ("path", "name", "query", "body", "header")

# The patterns below read text from the network, so they must take linear time on any of
# it. Every quantifier is therefore possessive, and braces nest only so deep: each tag
# that is cut off inside a brace adds a level for the ones before it, which bounds how many
# of them can scan the same text.
_MAX_BRACE_DEPTH = 8


def _braced_pattern() -> str:
    """The pattern of a JSX ``{expression}``, with the strings and braces inside it."""
    quotes = "\"'`"
    text = [rf"[^{{}}\\{quotes}]++", r"\\[\s\S]"]
    text += [rf"{quote}(?:[^{quote}\\]++|\\[\s\S])*+{quote}" for quote in quotes]
    braced = rf"\{{(?:{'|'.join(text)})*+\}}"
    for _ in range(_MAX_BRACE_DEPTH - 1):
        braced = rf"\{{(?:{'|'.join([*text, braced])})*+\}}"
    return braced


_BRACED = _braced_pattern()
_ATTRIBUTE = rf"""([\w:-]++)(?:\s*+=\s*+("[^"]*+"|'[^']*+'|{_BRACED}))?+|{_BRACED}"""
_ATTRIBUTE_RE = re.compile(_ATTRIBUTE)

# Code, in which nothing is a tag: a fenced block, to the end of the text if it is not
# closed, or a code span within a line.
_CODE = (
    r"^[ \t>]*+(?P<fence>`{3,}+(?=[^`\n]*+$)|~{3,}+)[^\n]*+"
    r"(?:\n(?![ \t>]*+(?P=fence)[`~]*+[ \t]*+$)[^\n]*+)*+(?:\n[^\n]*+)?+"
    r"|(?<!`)(?P<ticks>`++)[^`\n]++(?P=ticks)(?!`)"
)
_TAG_NAMES = "|".join(sorted(_STRIP_TAGS | _ADMONITION_TAGS))
_CODE_OR_TAG_RE = re.compile(
    rf"{_CODE}"
    rf"|<(?P<open>{_TAG_NAMES})(?![\w:.-])(?P<attributes>(?:\s*+(?:{_ATTRIBUTE}))*+)\s*+(?P<empty>/)?+>"
    rf"|</(?P<close>{_TAG_NAMES})\s*+>",
    re.MULTILINE,
)
_COLLAPSE_BLANKS_RE = re.compile(r"\n{3,}")


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------


def _estimate_tokens(text: str) -> int:
    """Estimate token count from character length."""
    return len(text) // _CHARS_PER_TOKEN


def _make_chunk_id(source_url: str, section_path: str, chunk_index: int) -> str:
    """Deterministic chunk ID from source URL, section heading path, and index."""
    raw = f"{source_url}|{section_path}|{chunk_index}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _split_into_pages(full_text: str) -> list[tuple[str, str, str]]:
    """Split llms-full.txt into ``(title, source_url, body)`` tuples.

    Page boundaries are identified by a line starting with ``# ``
    immediately followed by a line starting with ``Source: ``.
    """
    lines = full_text.split("\n")
    boundary_indices: list[int] = []

    for i in range(len(lines) - 1):
        if lines[i].startswith("# ") and lines[i + 1].startswith("Source: "):
            boundary_indices.append(i)

    pages: list[tuple[str, str, str]] = []
    for idx, start in enumerate(boundary_indices):
        title = lines[start][2:].strip()
        source_url = lines[start + 1][len("Source: ") :].strip()
        body_start = start + 2
        body_end = boundary_indices[idx + 1] if idx + 1 < len(boundary_indices) else len(lines)
        body = "\n".join(lines[body_start:body_end]).strip()
        pages.append((title, source_url, body))

    return pages


def _make_admonition(tag_name: str, text: str) -> str:
    """Write the text of an admonition as a blockquote."""
    bq_lines = [f"> {line}" if line.strip() else ">" for line in text.strip().split("\n")]
    # Replace the first line prefix with the bold label
    bq_lines[0] = f"> **{tag_name}:** {bq_lines[0][2:]}"
    return "\n".join(bq_lines)


def _render_field_tag(tag_attributes: str) -> str:
    """Write the opening tag of a field as text, much as the docs site's own .md pages do.

    ``<ParamField path="timeout" type="float" required>`` becomes
    ``**timeout** `float` *required*``.
    """
    attributes: dict[str, str] = {}
    for match in _ATTRIBUTE_RE.finditer(tag_attributes):
        key, value = match.groups()
        if key is None:  # ``{...spread}``
            continue
        if value is None:  # a bare attribute, such as ``required``, is true
            attributes[key] = "true"
        else:
            attributes[key] = value[1:-1].strip() if value.startswith("{") else value[1:-1]
    # An API parameter has its name in the attribute that says where it is sent.
    name = next(filter(None, map(attributes.get, _FIELD_NAME_ATTRIBUTES)), None)
    if not name:
        return ""
    parts = [f"**{name}**"]
    if attributes.get("type"):
        parts.append(f"`{attributes['type']}`")
    parts += [f"*{flag}*" for flag in ("required", "deprecated") if attributes.get(flag) == "true"]
    if "default" in attributes:
        default = attributes["default"] or '""'
        parts.append(f"(default: `{default}`)")
    return " ".join(parts)


def _clean_mintlify_tags(text: str) -> str:
    """Convert Mintlify XML-like tags to clean markdown.

    - Admonition tags (Note, Warning, Tip, Info) become blockquotes.
    - Field tags (ParamField, ResponseField) become a line with the name, type and default.
    - Structural/UI tags are stripped, preserving inner content.

    One pass finds every tag, so that no step sees what another wrote. What is not a whole
    tag stays as it is, and so does code.
    """
    parts: list[str] = []
    # The admonitions that are open: the name, and where in ``parts`` its tag is. None is
    # open twice, so there are at most as many as there are kinds.
    admonitions: dict[str, int] = {}
    position = 0
    for match in _CODE_OR_TAG_RE.finditer(text):
        parts.append(text[position : match.start()])
        position = match.end()
        opened, closed = match["open"], match["close"]
        if opened in _FIELD_TAGS:
            parts.append(_render_field_tag(match["attributes"]))
        elif opened in _ADMONITION_TAGS and not match["empty"]:
            admonitions.setdefault(opened, len(parts))
            parts.append(match[0])  # stays if nothing closes it
        elif closed in admonitions:
            start = admonitions[closed]
            parts[start:] = [_make_admonition(closed, "".join(parts[start + 1 :]))]
            admonitions = {name: at for name, at in admonitions.items() if at < start}
        elif not opened and not closed:
            parts.append(match[0])  # code
    parts.append(text[position:])

    # Collapse resulting blank lines
    return _COLLAPSE_BLANKS_RE.sub("\n\n", "".join(parts)).strip()


def _split_into_sections(markdown: str) -> list[tuple[str, str]]:
    """Split markdown into (heading, body) sections.

    Returns a list of (section_heading, section_content) tuples.
    The first entry may have heading="" if there's content before any heading.
    Headings inside fenced code blocks are ignored.
    """
    heading_pattern = re.compile(r"^(#{1,6})\s+(.+)$", re.MULTILINE)
    fences = fenced_ranges(markdown)
    parts: list[tuple[str, str]] = []
    last_end = 0
    last_heading = ""

    for match in heading_pattern.finditer(markdown):
        if inside_fence(match.start(), fences):
            continue
        # Content before this heading belongs to the previous section
        content_before = markdown[last_end : match.start()].strip()
        if content_before or last_heading:
            parts.append((last_heading, content_before))
        last_heading = match.group(2).strip()
        last_end = match.end()

    # Remaining content after the last heading
    remaining = markdown[last_end:].strip()
    if remaining or last_heading:
        parts.append((last_heading, remaining))

    # If no sections found, treat entire content as one section
    if not parts and markdown.strip():
        parts.append(("", markdown.strip()))

    return parts


def _chunk_section(
    section_content: str,
    max_tokens: int,
    overlap_tokens: int,
) -> list[str]:
    """Split a section into chunks respecting token limits.

    Uses paragraph boundaries when possible, falls back to sentence splitting.
    """
    if _estimate_tokens(section_content) <= max_tokens:
        return [section_content] if section_content.strip() else []

    max_chars = max_tokens * _CHARS_PER_TOKEN
    overlap_chars = overlap_tokens * _CHARS_PER_TOKEN

    # Split by paragraphs first
    paragraphs = re.split(r"\n\n+", section_content)
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for para in paragraphs:
        para_len = len(para)
        if current_len + para_len + 2 > max_chars and current:
            # Flush current chunk
            chunk_text = "\n\n".join(current)
            chunks.append(chunk_text)
            # Overlap: keep last paragraph(s) that fit in overlap
            overlap_parts: list[str] = []
            overlap_len = 0
            for p in reversed(current):
                if overlap_len + len(p) + 2 <= overlap_chars:
                    overlap_parts.insert(0, p)
                    overlap_len += len(p) + 2
                else:
                    break
            current = overlap_parts + [para]
            current_len = sum(len(p) for p in current) + 2 * (len(current) - 1)
        else:
            current.append(para)
            current_len += para_len + (2 if current_len > 0 else 0)

    if current:
        chunk_text = "\n\n".join(current)
        if chunk_text.strip():
            chunks.append(chunk_text)

    return chunks


def chunk_markdown(
    markdown: str,
    source_url: str,
    max_tokens: int = 512,
    overlap_tokens: int = 50,
    title: str | None = None,
) -> list[ChunkedRecord]:
    """Chunk markdown into ChunkedRecord objects.

    Section-aware: splits on headings first, then chunks each section
    if it exceeds the token limit. When ``title`` (the page's human-readable
    heading) is supplied, it is persisted on every chunk's ``metadata["title"]``
    so retrieval can surface it instead of falling back to the URL path.
    """
    sections = _split_into_sections(markdown)
    records: list[ChunkedRecord] = []
    now = datetime.now(timezone.utc)
    url_path = urlparse(source_url).path
    # Global counter ensures unique IDs even when section headings repeat
    global_chunk_idx = 0

    for section_heading, section_body in sections:
        # Build full section text: include heading in content for context
        if section_heading:
            full_text = (
                f"## {section_heading}\n\n{section_body}"
                if section_body
                else f"## {section_heading}"
            )
        else:
            full_text = section_body

        if not full_text.strip():
            continue

        chunks = _chunk_section(full_text, max_tokens, overlap_tokens)

        metadata: dict[str, str] = {"section": section_heading}
        if title:
            metadata["title"] = title

        for chunk_text in chunks:
            chunk_id = _make_chunk_id(source_url, "chunk", global_chunk_idx)
            global_chunk_idx += 1
            record = ChunkedRecord(
                chunk_id=chunk_id,
                content=chunk_text,
                content_type="doc",
                source_url=source_url,
                path=url_path,
                indexed_at=now,
                metadata=dict(metadata),
            )
            records.append(record)

    return records


# ---------------------------------------------------------------------------
# DocsCrawler class
# ---------------------------------------------------------------------------


class DocsCrawler:
    """Docs ingester that fetches llms-full.txt from docs.pipecat.ai.

    Downloads the pre-rendered documentation file, splits into per-page
    sections, cleans Mintlify tags, chunks per policy, and writes
    ChunkedRecord objects via an IndexWriter.
    """

    def __init__(
        self,
        index_writer: IndexWriter,
        source_config: SourceConfig | None = None,
        chunking_config: ChunkingConfig | None = None,
    ) -> None:
        self._writer = index_writer
        self._source = source_config or SourceConfig()
        self._chunking = chunking_config or ChunkingConfig()
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=60.0,
                follow_redirects=True,
                headers={"User-Agent": "PipecatContextHub/0.1"},
            )
        return self._client

    async def fetch_llms_txt(self) -> str:
        """Fetch the llms-full.txt file from docs.pipecat.ai."""
        client = await self._get_client()
        body = bytearray()
        async with client.stream("GET", self._source.docs_llms_txt_url) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > _MAX_LLMS_TXT_BYTES:
                    raise ValueError(
                        f"llms-full.txt exceeded the safety limit ({_MAX_LLMS_TXT_BYTES} bytes)"
                    )

            encoding = response.encoding or "utf-8"
            return body.decode(encoding, errors="replace")

    async def ingest(self, prefetched_text: str | None = None) -> IngestResult:
        """Fetch llms-full.txt and ingest all documentation pages.

        Args:
            prefetched_text: Optional pre-fetched llms-full.txt content from a
                prior ``fetch_llms_txt`` call, avoiding a redundant download.
        """
        start = time.monotonic()
        errors: list[str] = []
        all_records: list[ChunkedRecord] = []

        if prefetched_text is not None:
            raw_text = prefetched_text
        else:
            try:
                raw_text = await self.fetch_llms_txt()
            except Exception as e:
                return IngestResult(
                    source=self._source.docs_url,
                    errors=[f"Failed to fetch llms-full.txt: {e}"],
                    duration_seconds=time.monotonic() - start,
                )

        pages = _split_into_pages(raw_text)
        logger.info("Parsed %d pages from llms-full.txt", len(pages))

        for title, source_url, body in pages:
            try:
                cleaned = _clean_mintlify_tags(body)
                full_content = f"# {title}\n\n{cleaned}" if cleaned else f"# {title}"
                records = chunk_markdown(
                    full_content,
                    source_url=source_url,
                    max_tokens=self._chunking.doc_max_tokens,
                    overlap_tokens=self._chunking.doc_overlap_tokens,
                    title=title,
                )
                all_records.extend(records)
            except Exception as e:
                errors.append(f"Processing page '{title}': {e}")

        if not all_records and not errors:
            # An error page that is sent as a success looks like this.
            errors.append(f"No documentation pages found in {self._source.docs_llms_txt_url}")

        upserted = 0
        if all_records:
            try:
                upserted = await self._writer.upsert(all_records)
            except FatalIndexError:
                # The post-write HNSW guard tripped: the index is corrupt, so
                # abort the whole refresh instead of recording a per-source error
                # and carrying on writing into it.
                raise
            except Exception as e:
                errors.append(f"Upsert failed: {e}")

        duration = time.monotonic() - start
        logger.info(
            "Docs ingest complete: %d pages, %d chunks, %.1fs",
            len(pages),
            upserted,
            duration,
        )
        return IngestResult(
            source=self._source.docs_url,
            records_upserted=upserted,
            errors=errors,
            duration_seconds=duration,
        )

    async def close(self) -> None:
        """Close the HTTP client."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None
