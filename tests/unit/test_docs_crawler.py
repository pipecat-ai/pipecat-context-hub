"""Tests for the docs crawler service (llms-full.txt ingester)."""

from __future__ import annotations

import re
import time
from datetime import timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from pipecat_context_hub.services.index.errors import IncompatibleIndexFormatError
from pipecat_context_hub.services.ingest.docs_crawler import (
    DocsCrawler,
    _MARK_RE,
    _MAX_LLMS_TXT_BYTES,
    _PARAGRAPH_END_RE,
    _clean_mintlify_tags,
    _make_chunk_id,
    _split_into_pages,
    _split_into_sections,
    chunk_markdown,
)
from pipecat_context_hub.shared.config import ChunkingConfig, SourceConfig
from pipecat_context_hub.shared.markdown import extract_section, fenced_ranges, heading_titles
from pipecat_context_hub.shared.types import ChunkedRecord, IngestResult


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

SAMPLE_LLMS_TXT = """\
# Getting Started
Source: https://docs.pipecat.ai/guides/getting-started

Welcome to Pipecat. Install with pip:

```python
pip install pipecat-ai
```

## Configuration

Configure your pipeline by creating a config file.

<Note>Make sure to set your API keys before running.</Note>

<ParamField type="string">
  The API key for authentication.
</ParamField>

## Running

Run your bot with the following command:

```python
python bot.py
```

# API Reference
Source: https://docs.pipecat.ai/api/reference

The Pipecat API reference.

## Pipeline

<Warning>This API is in beta.</Warning>

The Pipeline class is the core abstraction.

# Telephony
Source: https://docs.pipecat.ai/guides/telephony

Set up telephony integrations.

## Twilio

<Tip>Use websockets for best performance.</Tip>

<Card title="Twilio Guide" href="/twilio">
  Step-by-step Twilio setup.
</Card>
"""


@pytest.fixture
def mock_writer() -> AsyncMock:
    writer = AsyncMock()
    writer.upsert = AsyncMock(return_value=5)
    writer.delete_by_source = AsyncMock(return_value=0)
    return writer


@pytest.fixture
def source_config() -> SourceConfig:
    return SourceConfig(docs_url="https://docs.pipecat.ai/")


@pytest.fixture
def chunking_config() -> ChunkingConfig:
    return ChunkingConfig(doc_max_tokens=512, doc_overlap_tokens=50)


@pytest.fixture
def crawler(
    mock_writer: AsyncMock,
    source_config: SourceConfig,
    chunking_config: ChunkingConfig,
) -> DocsCrawler:
    return DocsCrawler(
        index_writer=mock_writer,
        source_config=source_config,
        chunking_config=chunking_config,
    )


# ---------------------------------------------------------------------------
# Unit tests: _make_chunk_id
# ---------------------------------------------------------------------------


class TestMakeChunkId:
    def test_deterministic(self):
        """Same inputs produce the same chunk_id."""
        id1 = _make_chunk_id("https://docs.pipecat.ai/foo", "section-a", 0)
        id2 = _make_chunk_id("https://docs.pipecat.ai/foo", "section-a", 0)
        assert id1 == id2

    def test_different_inputs_different_ids(self):
        """Different inputs produce different chunk_ids."""
        id1 = _make_chunk_id("https://docs.pipecat.ai/foo", "section-a", 0)
        id2 = _make_chunk_id("https://docs.pipecat.ai/foo", "section-b", 0)
        id3 = _make_chunk_id("https://docs.pipecat.ai/foo", "section-a", 1)
        assert id1 != id2
        assert id1 != id3

    def test_returns_hex_string(self):
        result = _make_chunk_id("url", "section", 0)
        assert len(result) == 16
        assert all(c in "0123456789abcdef" for c in result)


# ---------------------------------------------------------------------------
# Unit tests: _split_into_pages
# ---------------------------------------------------------------------------


class TestSplitIntoPages:
    def test_splits_multiple_pages(self):
        pages = _split_into_pages(SAMPLE_LLMS_TXT)
        assert len(pages) == 3

    def test_extracts_titles(self):
        pages = _split_into_pages(SAMPLE_LLMS_TXT)
        assert pages[0][0] == "Getting Started"
        assert pages[1][0] == "API Reference"
        assert pages[2][0] == "Telephony"

    def test_extracts_source_urls(self):
        pages = _split_into_pages(SAMPLE_LLMS_TXT)
        assert pages[0][1] == "https://docs.pipecat.ai/guides/getting-started"
        assert pages[1][1] == "https://docs.pipecat.ai/api/reference"
        assert pages[2][1] == "https://docs.pipecat.ai/guides/telephony"

    def test_body_excludes_title_and_source(self):
        pages = _split_into_pages(SAMPLE_LLMS_TXT)
        body = pages[0][2]
        assert not body.startswith("# Getting Started")
        assert "Source:" not in body

    def test_body_has_content(self):
        pages = _split_into_pages(SAMPLE_LLMS_TXT)
        assert "Welcome to Pipecat" in pages[0][2]
        assert "Pipeline class" in pages[1][2]

    def test_hash_comment_in_code_not_boundary(self):
        text = (
            "# Page\nSource: https://docs.pipecat.ai/page\n\n"
            "```python\n# this is a comment\ncode = 1\n```\n"
        )
        pages = _split_into_pages(text)
        assert len(pages) == 1
        assert "# this is a comment" in pages[0][2]

    def test_empty_input(self):
        assert _split_into_pages("") == []

    def test_no_source_line(self):
        """A heading without a Source: line is not a page boundary."""
        text = "# Just a heading\nSome content.\n"
        assert _split_into_pages(text) == []


# ---------------------------------------------------------------------------
# Unit tests: _clean_mintlify_tags
# ---------------------------------------------------------------------------


class TestCleanMintlifyTags:
    def test_strips_paramfield(self):
        text = '<ParamField type="string">\n  API key\n</ParamField>'
        result = _clean_mintlify_tags(text)
        assert "<ParamField" not in result
        assert "API key" in result

    @pytest.mark.parametrize(
        ("tag", "line"),
        [
            # Every form that docs.pipecat.ai used on 2026-12-30.
            (
                '<ParamField path="timeout" type="float" required>',
                "**timeout** `float` *required*",
            ),
            (
                '<ParamField\n  path="x"\n  type="int | None"\n  default="None"\n>',
                "**x** `int | None` (default: `None`)",
            ),
            (
                '<ParamField path="fatal" type="bool" default="False" deprecated>',
                "**fatal** `bool` *deprecated* (default: `False`)",
            ),
            ('<ParamField path="id" type="string" required={false}>', "**id** `string`"),
            (
                '<ParamField path="label" type="string" required={true} default="rtvi-ai">',
                "**label** `string` *required* (default: `rtvi-ai`)",
            ),
            (
                """<ParamField path="extra" type="Mapping[str, Any]" default='{"a": True}'>""",
                '**extra** `Mapping[str, Any]` (default: `{"a": True}`)',
            ),
            (
                '<ParamField path="metadata" type="Record<string, unknown>" optional>',
                "**metadata** `Record<string, unknown>`",
            ),
            (
                '<ParamField path="on_bus_message" type="async (message: BusMessage) -> None">',
                "**on_bus_message** `async (message: BusMessage) -> None`",
            ),
            (
                '<ResponseField name="video" type="boolean" default={false}>',
                "**video** `boolean` (default: `false`)",
            ),
            ('<ResponseField name="Returns">', "**Returns**"),
            ('<ParamField path="key" type="str" default="">', '**key** `str` (default: `""`)'),
            # Other valid JSX.
            ('<ParamField path="key" default={""}>', '**key** (default: `""`)'),
            ("<ParamField path='key' default=''>", '**key** (default: `""`)'),
            ('<ParamField path="prefix" default="DTMF: ">', "**prefix** (default: `DTMF: `)"),
            ('<ParamField path = "id"\ttype= "str" required = {true}>', "**id** `str` *required*"),
            ('<ParamField path="id"type="str"required>', "**id** `str` *required*"),
            (
                '<ParamField path="o" default={JSON.stringify({enabled: true})} required>',
                "**o** *required* (default: `JSON.stringify({enabled: true})`)",
            ),
            (
                """<ParamField path="o" default={{a: "}", b: '{', c: `>`, d: "\\"}"}}>""",
                """**o** (default: ``{a: "}", b: '{', c: `>`, d: "\\"}"}``)""",
            ),
            ('<ParamField {...{path: "x"}} path="id" data-x:y="1">', "**id**"),
            ('<ParamField path="a" type="b \n\n  c" default="\n">', "**a** `b c` (default: ` `)"),
            ('<ParamField query="page" type="int">', "**page** `int`"),
            ('<ParamField body="user.name">', "**user.name**"),
            ('<ParamField header="X-Key">', "**X-Key**"),
        ],
    )
    def test_a_field_keeps_its_name_type_and_default(self, tag: str, line: str):
        name = tag[1:].split()[0]
        result = _clean_mintlify_tags(f"{tag}\n  What it does.\n</{name}>")
        assert result == f"{line}\n  What it does."

    def test_a_self_closing_field_keeps_its_name(self):
        assert _clean_mintlify_tags('<ParamField path="a" type="str" />') == "**a** `str`"

    _FIELD = '<ParamField\n  path="id"\n  type="str"\n  required\n>\n  The id.\n</ParamField>'

    @pytest.mark.parametrize("fence", ["```", "~~~~"])
    @pytest.mark.parametrize("indent", ["", "    ", "> "])
    @pytest.mark.parametrize("info", ["", "mdx theme={null}"])
    @pytest.mark.parametrize("closed", [True, False])
    @pytest.mark.parametrize("tag", ["Note", "ParamField", "Card"])
    def test_code_is_kept(self, fence: str, indent: str, info: str, closed: bool, tag: str):
        """An example that shows a tag is about that tag."""
        example = f'<{tag} path="a" required>\n{fence[:-1]}\nText\n</{tag}>\n<Note>\n<Tip>x</Tip>'
        lines = [fence + info, *example.split("\n"), *([fence] if closed else [])]
        block = "\n".join(indent + line for line in lines)
        assert _clean_mintlify_tags(block) == block
        after = "\n\n<Card>Text</Card>" if closed else ""
        cleaned = _clean_mintlify_tags(f"{self._FIELD}\n\n{block}{after}")
        assert cleaned == f"**id** `str` *required*\n  The id.\n\n{block}" + after.replace(
            "<Card>Text</Card>", "Text"
        )

    # What stands before the first line of a block and before the others.
    _CONTAINERS = [
        ("", ""),
        ("    ", "    "),
        ("\t", "\t"),
        ("> ", "> "),
        (">", ">"),
        ("- ", "  "),
        ("* ", "  "),
        ("+   ", "    "),
        ("-\t", "\t"),
        ("1. ", "   "),
        ("10) ", "    "),
        ("- - ", "    "),
        ("> 1. ", ">    "),
        ("- > ", "  > "),
    ]
    # Each has a tag, and one thing that something in the cleanup could take for its own.
    _CODE = {
        "blank lines": "a\n\n\n\n<Note>\n\n\nb",
        "spaces": "a  \n   \n\t\n<Card>  ",
        "backticks": "`<Card>\n``<Note>\n``` x\n~~~ x",
        "a field": '<ParamField\n  path="a"\n>\nText\n</ParamField>',
        "markdown": "# <Card>\n- <Tip>x</Tip>\n> <Note>\n1. x",
    }

    @pytest.mark.parametrize("line_ending", ["\n", "\r\n", "\r"])
    @pytest.mark.parametrize("fence", ["```", "~~~", "`````mdx theme={null}", "~~~~ `x`"])
    @pytest.mark.parametrize(
        ("first", "others", "closed_by"),
        [(*lines, by) for lines in _CONTAINERS for by in ("fence", "longer fence")]
        # Without a container, only the end of the page closes it otherwise.
        + [(*lines, "container") for lines in _CONTAINERS if lines[0].strip()],
    )
    def test_every_code_block_is_kept(
        self, first: str, others: str, fence: str, closed_by: str, line_ending: str
    ):
        """And what is around it is cleaned."""
        ticks = fence[: len(fence) - len(fence.lstrip(fence[0]))]
        end = {"fence": [ticks], "longer fence": [f"{ticks}{ticks[0]}  "], "container": []}
        for what, code in self._CODE.items():
            lines = [fence, *code.split("\n"), *end[closed_by]]
            block = first + "\n".join([lines[0], *(others + line for line in lines[1:])])
            page = f"{self._FIELD}\n\n{block}\nx <Card>`<Tip>` Text</Card>\n<Info>y</Info>"
            assert _clean_mintlify_tags(page.replace("\n", line_ending)) == (
                f"**id** `str` *required*\n  The id.\n\n{block}\nx `<Tip>` Text\n> **Info:** y"
            ), what

    def test_the_index_has_code_as_it_is(self):
        """Also of a section that is longer than a chunk."""
        code = "```python\n" + "\n\n\n".join(f"def f{i}():\n    pass" for i in range(20)) + "\n```"
        page = f"## Code\n\n{'Text. ' * 60}\n\n\n\n{code}\n\n\n\nEnd."
        records = chunk_markdown(_clean_mintlify_tags(page), "https://x.org/a", 200, 0)
        assert len(records) > 1
        whole = "\n\n".join(record.content for record in records)
        assert whole == f"## Code\n\n{('Text. ' * 60)}\n\n{code}\n\nEnd."

    def test_a_fence_in_an_indented_string_does_not_end_the_code(self):
        code = (
            '```python\ndef template():\n    return """\n    ```mdx\n'
            '    <ParamField path="timeout" type="float">\n    ```\n    """\n```'
        )
        assert _clean_mintlify_tags(f"{code}\n\n<Card>x</Card>") == f"{code}\n\nx"

    @pytest.mark.parametrize(
        "code", ["    ```toml\n    # a\n    ```", "    - ~~~\n      # a\n      ~~~"]
    )
    @pytest.mark.parametrize("before", ["", "## First\n\n", "Text.\n\n## First\n\n  \n"])
    @pytest.mark.parametrize("tag", ["", "<Tabs>\n  <Tab>\n"])
    def test_an_indented_block_at_the_start_ends_where_it_did(
        self, code: str, before: str, tag: str
    ):
        """Of a page or section, where the space around the text is removed."""
        text = (
            f"# Page\nSource: https://x.org/a\n\n{before}{tag}{code}\n\n## Next\n\n<Card>x</Card>"
        )
        [(title, url, body)] = _split_into_pages(text)
        records = chunk_markdown(f"# {title}\n\n{_clean_mintlify_tags(body)}", url)
        page = "\n\n".join(record.content for record in records)
        assert heading_titles(page) == ["Page", *(["First"] if before else []), "Next"]
        assert code in page
        assert page.endswith("## Next\n\nx")

    @pytest.mark.parametrize(
        "block", ["```mdx\n<Card>\n\n\nx\n```", "    ~~~\n    x\n    ~~~", "1. ```\n   x\n   ```"]
    )
    def test_code_at_the_start_of_an_admonition(self, block: str):
        """The label is not in front of the fence, where the fence would be text."""
        cleaned = _clean_mintlify_tags(f"<Tip>\n{block}\n</Tip>\n\n# Title")
        quoted = "\n".join(f"> {line}" if line else ">" for line in block.split("\n"))
        assert cleaned == f"> **Tip:**\n{quoted}\n\n# Title"
        assert len(fenced_ranges(cleaned)) == 1

    @pytest.mark.parametrize("indent", range(9))
    @pytest.mark.parametrize("before", ["", "See:\n"])
    @pytest.mark.parametrize("after", ["", "\n{}Then run it.", "\nThen run it.", "\n\n{}## Next"])
    @pytest.mark.parametrize("nested", [False, True])
    def test_code_in_an_admonition_ends_where_it_did(
        self, indent: int, before: str, after: str, nested: bool
    ):
        space = " " * indent
        lines = ["```python", "x = 1", "```"]
        text = f"{before}{space}" + f"\n{space}".join(lines) + after.format(space)
        page, quote = f"<Note>\n{text}\n</Note>", "> "
        if nested:
            page, quote = f"<Tip>\n{page}\nLast.\n</Tip>", "> > "
        cleaned = _clean_mintlify_tags(page)
        [(start, end)] = fenced_ranges(cleaned)
        assert cleaned[start:end] == f"\n{quote}{space}".join(lines)

    def test_code_in_an_admonition_is_kept(self):
        code = '```mdx\n<Note>\n<ParamField path="a">\n</Note>\n```'
        quoted = code.replace("\n", "\n> ")
        assert _clean_mintlify_tags(f"<Tip>\nSee:\n{code}\n</Tip>") == (
            f"> **Tip:** See:\n> {quoted}"
        )

    def test_a_code_span_is_kept(self):
        text = "Use `<Note>` or ``<ParamField path=`x`>`` and `</Note>`."
        assert _clean_mintlify_tags(text) == text
        assert _clean_mintlify_tags("A ` and <Card>x</Card>") == "A ` and x"
        assert _clean_mintlify_tags("```a``` <Card>x</Card>\n<Card>y</Card>") == "```a``` x\ny"

    @pytest.mark.parametrize("size", [1, 2, 3, 5])
    @pytest.mark.parametrize("space", ["", " ", "\n", "\n  "])
    @pytest.mark.parametrize(
        "code", ["<Note>x</Note>", "<Card> {} <Card>", "<Note>Use the {} field.</Note>", "\\"]
    )
    def test_every_code_span_is_kept(self, size: int, space: str, code: str):
        """Whatever its length, and with the backticks of other lengths that it holds."""
        for inner in {1, 2, 3, 4} - {size}:
            ticks = "`" * size
            span = f"{ticks}a{space}{code.format('`' * inner)}{space}b{ticks}"
            text = f"<Card>See {span} or {span}.</Card> <Tip>x</Tip>"
            assert _clean_mintlify_tags(text) == f"See {span} or {span}. > **Tip:** x"

    @pytest.mark.parametrize(
        ("text", "cleaned"),
        [
            # A paragraph ends, and with it the text where a backtick can have its pair.
            *(
                (f"a ` b\n{line}<Card>x</Card> ` c", f"a ` b\n{line}x ` c")
                for line in ("\n", "> \n> ", "# ", "- ", "2. ", "| ")
            ),
            ("a ` b\n<Card>\nx ` c\n</Card>", "a ` b\n\nx ` c"),
            ("a ` b\n<Card\n> </Card>\nx ` c", "a ` b\n \nx ` c"),
            # A line with text after the tags is part of one.
            ("a ` b\n<Card\n> <Note>x ` c", "a ` b\n<Card\n> <Note>x ` c"),
            ("a ` b\n```\nx ` <Card>\n```", "a ` b\n```\nx ` <Card>\n```"),
            # A backslash makes the character after it text.
            (r"a \` <Card>x</Card> \` b", r"a \` x \` b"),
            (r"a \\`<Card>` b", r"a \\`<Card>` b"),
            (r"a \<Card> b", r"a \<Card> b"),
            # The one that starts first counts.
            ('<ParamField path="a`b"> ` <Card>', "**``a`b``** `"),
            # Two spans stay two.
            ("`a`<Icon />`b`", "`a` `b`"),
        ],
    )
    def test_what_is_a_code_span(self, text: str, cleaned: str):
        assert _clean_mintlify_tags(text) == cleaned

    @pytest.mark.parametrize(
        "name", ["a", "on_x", "f()", "--x", "**kw", "*a", "_a_", "a`b", "`a`", "a[b]"]
    )
    @pytest.mark.parametrize(
        "value", ["str", "a`b", "`a`", "``", "a ``` b", "**x**", "a\n  b", '"x"']
    )
    @pytest.mark.parametrize(
        ("before", "after"), [("", ""), ("x", "y"), ("`x`", "`y`"), ("\n", "\n")]
    )
    def test_a_field_is_valid_markdown(self, name: str, value: str, before: str, after: str):
        """Each value can be read back, as CommonMark reads bold text and code spans."""
        text = f"{before}<ParamField path={{{name}}} type='{value}' default='{value}'>{after}"
        cleaned = _clean_mintlify_tags(text.replace(f"{{{name}}}", f'"{name}"'))
        code = r"(?<!`)(`+)(?!`)(.+?)(?<!`)\{}(?!`)"
        found = re.fullmatch(
            rf"(.*(?:\s|^))?\*\*(?:([^*`]+)|{code.format(3)})\*\* {code.format(5)}"
            rf" \(default: {code.format(7)}\)(\s.*)?",
            cleaned,
            re.DOTALL,
        )
        assert found, cleaned

        def shown(span: str) -> str:
            return span[1:-1] if span[0] == span[-1] == " " else span

        assert (found[2] or shown(found[4])) == name
        assert not (found[2] and re.search(r"[*`\[]|\b_|_\b", name))
        assert shown(found[6]) == shown(found[8]) == value.replace("\n  ", " ")
        assert (found[1] or "").strip() == before.strip()
        assert (found[9] or "").strip() == after.strip()

    @pytest.mark.parametrize("outer", ["Note", "Warning", "Tip", "Info"])
    def test_a_field_in_an_admonition(self, outer: str):
        assert _clean_mintlify_tags(f"<{outer}>\n{self._FIELD}\n</{outer}>") == (
            f"> **{outer}:** **id** `str` *required*\n>   The id."
        )

    @pytest.mark.parametrize(
        ("text", "cleaned"),
        [
            (
                "<Warning>\na\n<Tip>b</Tip>\nc\n</Warning>",
                "> **Warning:** a\n> > **Tip:** b\n> c",
            ),
            (
                "<Tip>\na\n<Warning>b</Warning>\nc\n</Tip>",
                "> **Tip:** a\n> > **Warning:** b\n> c",
            ),
            ("<Card><Note>a</Note></Card>", "> **Note:** a"),
            # Not closed.
            ("<Note>a", "a"),
            ("a</Note>", "a"),
            ("<Note>a<Note>b</Note>", "> **Note:** ab"),
            ("<Note>a<Tip>b</Note>c</Tip>", "> **Note:** ab c"),
            # Not a whole tag, or not one of Mintlify's.
            ('<ParamField path="a" type="b\ntext', '<ParamField path="a" type="b\ntext'),
            ("<Cards>a</Cards>", "<Cards>a</Cards>"),
            ("<Note />a", "a"),
        ],
    )
    def test_tags_in_tags(self, text: str, cleaned: str):
        assert _clean_mintlify_tags(text) == cleaned

    @pytest.mark.parametrize(
        "before", ["", "\n", "<Note>", '<ParamField path="a"', '<ParamField path="*', "<Icon a={'"]
    )
    # A pattern that needs something at the end tries again from each place when it is not there.
    @pytest.mark.parametrize("after", ["", 'b">'])
    @pytest.mark.parametrize(
        "repeated",
        [
            " ",
            "\n",
            "`",
            "```\n",
            "~~~~\n",
            "a ",
            "<Note>",
            "<Note></Note>",
            "<Note><Tip><Info><Warning>",
            "<ParamField ",
            "<ParamField a=",
            '<ParamField a="',
            '<ParamField a="" ',
            "<ParamField a={",
            "<ParamField a={}",
            "<ParamField a={'\"`",
            '<ParamField a={"\\"',
            '<ParamField a={\\"',
            "<ParamField a={`` ",
            "{",
            "{}",
            "\\",
            "\t",
            "\n<Card>",
            "<Card\n>",
            '<Card\na="1"\n>\t',
            "</Card\n>",
            "<Card>\n>",
            "- ",
            "> ",
            "1. ```\n",
            "a `b\n",
            "a ``b `c\n\n",
            "<Note>`</Note>``",
        ],
    )
    def test_the_time_is_linear(self, before: str, repeated: str, after: str):
        """The text comes from the network. A step that scans it again for each tag, brace
        or space takes minutes here, and this one a few hundredths of a second."""
        text = before + repeated * (400_000 // len(repeated))
        if repeated == "- ":
            text += "\n" * 400_000
        text += after
        started = time.process_time()
        _clean_mintlify_tags(text)
        assert time.process_time() - started < 5

    def test_no_group_is_repeated(self):
        """Python 3.11 and early 3.12 raise a SystemError for some texts if one is, and CI
        runs on neither. So a group in a repeated tag or attribute must fail here."""
        assert list(_PARAGRAPH_END_RE.groupindex) == ["text"]
        assert _PARAGRAPH_END_RE.groups == 1
        assert list(_MARK_RE.groupindex) == ["ticks", "open", "attributes", "empty", "close"]
        assert _MARK_RE.groups == 5

    def test_converts_note_to_blockquote(self):
        text = "<Note>Important info here.</Note>"
        result = _clean_mintlify_tags(text)
        assert "<Note>" not in result
        assert "**Note:**" in result
        assert "Important info" in result

    def test_converts_warning_to_blockquote(self):
        text = "<Warning>Be careful!</Warning>"
        result = _clean_mintlify_tags(text)
        assert "<Warning>" not in result
        assert "**Warning:**" in result
        assert "Be careful" in result

    def test_converts_tip_to_blockquote(self):
        text = "<Tip>Useful hint.</Tip>"
        result = _clean_mintlify_tags(text)
        assert "<Tip>" not in result
        assert "**Tip:**" in result

    def test_converts_info_to_blockquote(self):
        text = "<Info>Background info.</Info>"
        result = _clean_mintlify_tags(text)
        assert "**Info:**" in result

    def test_admonition_with_attributes(self):
        text = '<Note type="warning">Be careful here.</Note>'
        result = _clean_mintlify_tags(text)
        assert "<Note" not in result
        assert "**Note:**" in result
        assert "Be careful here." in result

    def test_warning_with_attributes(self):
        text = '<Warning title="Deprecation">Old API.</Warning>'
        result = _clean_mintlify_tags(text)
        assert "<Warning" not in result
        assert "**Warning:**" in result
        assert "Old API." in result

    def test_strips_card_tags(self):
        text = '<Card title="Foo" href="/bar">\n  Content here.\n</Card>'
        result = _clean_mintlify_tags(text)
        assert "<Card" not in result
        assert "</Card>" not in result
        assert "Content here." in result

    def test_strips_cardgroup(self):
        text = "<CardGroup>\n<Card>A</Card>\n<Card>B</Card>\n</CardGroup>"
        result = _clean_mintlify_tags(text)
        assert "<CardGroup>" not in result
        assert "A" in result
        assert "B" in result

    def test_strips_tabs(self):
        text = "<Tabs>\n<Tab>\nContent\n</Tab>\n</Tabs>"
        result = _clean_mintlify_tags(text)
        assert "<Tabs>" not in result
        assert "<Tab>" not in result
        assert "Content" in result

    def test_strips_steps(self):
        text = "<Steps>\n<Step>\nDo this\n</Step>\n</Steps>"
        result = _clean_mintlify_tags(text)
        assert "<Steps>" not in result
        assert "Do this" in result

    def test_strips_self_closing_tags(self):
        text = 'Before <Icon name="check" /> after.'
        result = _clean_mintlify_tags(text)
        assert "<Icon" not in result
        assert "Before" in result
        assert "after." in result

    def test_preserves_plain_markdown(self):
        text = "Regular markdown with **bold** and `code`."
        assert _clean_mintlify_tags(text) == text

    def test_collapses_blank_lines(self):
        text = "<Card>A</Card>\n\n\n\n<Card>B</Card>"
        result = _clean_mintlify_tags(text)
        assert "\n\n\n" not in result


# ---------------------------------------------------------------------------
# Unit tests: _split_into_sections
# ---------------------------------------------------------------------------


class TestSplitIntoSections:
    def test_splits_on_headings(self):
        md_text = "# Intro\n\nSome text.\n\n## Details\n\nMore text."
        sections = _split_into_sections(md_text)
        assert len(sections) == 2
        assert sections[0][0] == "Intro"
        assert sections[1][0] == "Details"

    def test_content_before_heading(self):
        md_text = "Preamble text.\n\n# First Heading\n\nBody."
        sections = _split_into_sections(md_text)
        assert len(sections) == 2
        assert sections[0][0] == ""  # no heading for preamble
        assert "Preamble" in sections[0][1]
        assert sections[1][0] == "First Heading"

    def test_no_headings(self):
        md_text = "Just a paragraph with no headings."
        sections = _split_into_sections(md_text)
        assert len(sections) == 1
        assert sections[0][0] == ""
        assert "paragraph" in sections[0][1]

    def test_empty_input(self):
        sections = _split_into_sections("")
        assert sections == []

    def test_ignores_headings_in_fenced_code_blocks(self):
        md_text = "# Real Heading\n\nSome text.\n\n```python\n# this is a comment\ncode = 1\n```\n\n## Another Heading\n\nMore text."
        sections = _split_into_sections(md_text)
        headings = [h for h, _ in sections]
        assert "this is a comment" not in headings
        assert "Real Heading" in headings
        assert "Another Heading" in headings

    def test_ignores_headings_in_tilde_fenced_blocks(self):
        md_text = "# Title\n\nIntro.\n\n~~~\n# comment in tilde fence\n~~~\n\n## End\n\nDone."
        sections = _split_into_sections(md_text)
        headings = [h for h, _ in sections]
        assert "comment in tilde fence" not in headings
        assert "Title" in headings
        assert "End" in headings

    def test_fenced_block_content_preserved_in_body(self):
        md_text = "# Title\n\n```\n# comment\ncode\n```"
        sections = _split_into_sections(md_text)
        assert len(sections) == 1
        assert "# comment" in sections[0][1]
        assert "code" in sections[0][1]

    def test_multiple_fenced_blocks(self):
        md_text = "# A\n\n```\n# not a heading\n```\n\n## B\n\n```\n# also not\n```"
        sections = _split_into_sections(md_text)
        headings = [h for h, _ in sections]
        assert headings == ["A", "B"]


# ---------------------------------------------------------------------------
# Unit tests: chunk_markdown
# ---------------------------------------------------------------------------


# Cut from https://docs.pipecat.ai/pipecat/learn/pipeline-termination.md, after the tags are cleaned.
_PIPELINE_TERMINATION = '''\
### 1. Graceful Termination

Graceful termination allows the bot to complete its current processing before shutting down. This is ideal when you want the bot to properly end a conversation. For example, after completing a specific task or reaching a natural conclusion.

**When to use:**

- Natural conversation endings
- Task completion scenarios
- When the bot should say goodbye

**Implementation options:**

Push an `EndFrame` from outside your pipeline:

```python
# From outside the pipeline
from pipecat.frames.frames import EndFrame

await worker.queue_frame(EndFrame())
```

Push an `EndWorkerFrame` downstream from inside your pipeline. Here `end_conversation` is a **direct function** — an `async` function whose first parameter is `params: FunctionCallParams`, with a Google-style docstring that becomes the tool description. Register it by passing the function itself in your tools list:

```python
from pipecat.frames.frames import EndWorkerFrame, TTSSpeakFrame
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.llm_service import FunctionCallParams


async def end_conversation(params: FunctionCallParams):
    """End the conversation and shut down the bot.

    Call this when the user says goodbye or the task is complete.
    """
    await params.llm.push_frame(TTSSpeakFrame("Have a nice day!"))

    # Resolve the function call so the LLM call doesn't hang
    await params.result_callback({"status": "ended"})

    # Signal that the worker should end after processing this frame
    await params.llm.push_frame(EndWorkerFrame(), FrameDirection.DOWNSTREAM)


# Pass the function directly in the tools list; it's registered automatically
context = LLMContext(tools=[end_conversation])
```

> **Warning:** Always call `params.result_callback(...)` in your handler before pushing the
>   end frame. Skipping it can leave the LLM function call unresolved. If you
>   don't want the LLM to respond, you can provide `None` as the result.

**How graceful termination works:**

1. `EndFrame` is queued and processes after any pending frames (like goodbye messages)
2. All processors shutdown when they receive the `EndFrame`
3. Once the `EndFrame` reaches the end of the pipeline, shutdown is complete
4. Resources are cleaned up and the process terminates

### 2. Immediate Termination

Immediate termination cancels the pipeline without waiting for pending frames to complete. This is appropriate when the user is no longer active in the conversation.
'''


class TestChunkMarkdown:
    def test_produces_records(self):
        records = chunk_markdown(
            "# Title\n\nSome content here.",
            source_url="https://docs.pipecat.ai/guide",
        )
        assert len(records) >= 1
        assert all(isinstance(r, ChunkedRecord) for r in records)

    def test_record_fields(self):
        records = chunk_markdown(
            "# Title\n\nSome content here.",
            source_url="https://docs.pipecat.ai/guide",
        )
        r = records[0]
        assert r.content_type == "doc"
        assert r.source_url == "https://docs.pipecat.ai/guide"
        assert r.path == "/guide"
        assert r.indexed_at.tzinfo == timezone.utc
        assert r.chunk_id  # non-empty
        assert "section" in r.metadata

    def test_title_persisted_to_metadata(self):
        """When a page title is supplied, every chunk carries it in metadata.

        Regression: the doc ingester captured the page title but never persisted
        it, so get_doc / search_docs fell back to the URL path as the title.
        """
        md_text = "# Events Overview\n\nIntro.\n\n## Handlers\n\nBody.\n"
        records = chunk_markdown(
            md_text,
            source_url="https://docs.pipecat.ai/events",
            title="Events Overview",
        )
        assert len(records) >= 2
        assert all(r.metadata.get("title") == "Events Overview" for r in records)

    def test_title_omitted_when_not_supplied(self):
        records = chunk_markdown("# T\n\nbody.", source_url="https://docs.pipecat.ai/x")
        assert all("title" not in r.metadata for r in records)

    def test_idempotent_chunk_ids(self):
        """Re-chunking same content produces same IDs."""
        md_text = "# Title\n\nSome content.\n\n## Section\n\nMore content."
        records1 = chunk_markdown(md_text, source_url="https://docs.pipecat.ai/page")
        records2 = chunk_markdown(md_text, source_url="https://docs.pipecat.ai/page")
        ids1 = [r.chunk_id for r in records1]
        ids2 = [r.chunk_id for r in records2]
        assert ids1 == ids2

    def test_respects_max_tokens(self):
        # Create content that exceeds the limit
        long_para = "word " * 200  # ~200 tokens at 4 chars/token ≈ 250 tokens
        md_text = f"# Title\n\n{long_para}\n\n{long_para}\n\n{long_para}"
        records = chunk_markdown(
            md_text,
            source_url="https://docs.pipecat.ai/long",
            max_tokens=100,
            overlap_tokens=10,
        )
        assert len(records) > 1

    def test_overlap_does_not_hide_a_section_of_pipeline_termination(self):
        """The overlap repeated the closing fence, which opened a block in the page of get_doc."""
        records = chunk_markdown(_PIPELINE_TERMINATION, "https://docs.pipecat.ai/x")
        assert "Immediate" not in records[1].content  # the first section has two chunks
        page = "\n\n".join(record.content for record in records)
        assert heading_titles(page) == ["1. Graceful Termination", "2. Immediate Termination"]
        section = extract_section(page, "2. Immediate Termination")
        assert section is not None and section.startswith(
            "## 2. Immediate Termination\n\nImmediate"
        )

    # A long paragraph, which does not fit in the overlap, and one that starts a new chunk.
    _LONG, _NEXT = "w" * 130, "n" * 120

    @pytest.mark.parametrize(
        ("before", "overlap", "after"),
        [
            # The overlap starts and ends in text.
            (f"{_LONG}\n\na", "a", _NEXT),
            (f"{_LONG}\n\n```\n# a\n```", "```\n# a\n```", _NEXT),
            (f"{_LONG}\n\n```\n# a\n\n# b\n```", "```\n# a\n\n# b\n```", _NEXT),
            (f"{_LONG}\n\na\n\n```\nb\n```\n\nc", "a\n\n```\nb\n```\n\nc", _NEXT),
            # It starts in a block and ends in text.
            (f"```py\n{_LONG}\n\n# a\n```", None, _NEXT),
            (f"```py\n{_LONG}\n\n# a\n```\n\nb", None, _NEXT),
            (f"```py\n{_LONG}\n\n# a\n```\nb", None, _NEXT),
            # It starts in text, or with the fence itself, and ends in a block.
            (f"{_LONG}\n\na\n\n```\n# b", None, f"# c\n{_NEXT}\n```"),
            (f"{_LONG}\n\n```\n# a", None, f"# b\n{_NEXT}\n```"),
            # Both are in the same block.
            (f"```\n{_LONG}\n\n# a", "# a", f"# b\n{_NEXT}\n```"),
            # They are in two blocks.
            (f"~~~\n{_LONG}\n\n# a\n~~~\n\n```\n# b", None, f"# c\n{_NEXT}\n```"),
            (f"```\n{_LONG}\n\na\n```\n\n````\n# b", None, f"# c\n{_NEXT}\n````"),
            # No paragraph fits.
            (_LONG, None, _NEXT),
            (f"```\n{_LONG}", None, f"# a\n{_NEXT}\n```"),
        ],
    )
    def test_overlap_repeats_both_fences_of_a_block_or_none(
        self, before: str, overlap: str | None, after: str
    ):
        """What the overlap would be is dropped as a whole, not cut at the fence."""
        records = chunk_markdown(f"# S\n\n{before}\n\n{after}\n\n# Next", "https://x.org/a", 50, 10)
        chunks = [record.content for record in records]
        second = after if overlap is None else f"{overlap}\n\n{after}"
        assert chunks == [f"## S\n\n{before}", second, "## Next"]
        assert heading_titles("\n\n".join(chunks)) == ["S", "Next"]

    @pytest.mark.parametrize("shift", range(0, 200, 5))
    def test_overlap_keeps_the_sections_wherever_the_chunks_end(self, shift: int):
        """Also if a section has many chunks, and some start with an overlap that has one."""
        blocks = "a\n\n```\n# b\n\n# c\n```\n\n~~~py\n# d\n\n\n# e\n\n# f\n~~~\n\n- ```\n  # g\n\n  h\n  ```"
        markdown = f"# S\n\n{'w' * shift}\n\n" + "\n\n".join([blocks] * 8) + "\n\n# Next"
        records = chunk_markdown(markdown, "https://x.org/a", 50, 10)
        assert len(records) >= 4
        assert heading_titles("\n\n".join(r.content for r in records)) == ["S", "Next"]

    @pytest.mark.parametrize("shift", range(0, 200, 5))
    def test_a_chunk_says_how_much_of_it_repeats_the_one_before(self, shift: int):
        """Without that text, the chunks are the page again, whatever it says twice itself."""
        long = "x" * 150  # starts a new chunk, so that what is before it is repeated
        blocks = f"same\n\nsame\n\n{long}\n\n```\n# b\n\n\n# c\n```\n\n~~~py\nd\n\n{long}\n~~~"
        body = f"{'w' * shift}\n\n" + "\n\n".join([blocks] * 8)
        records = chunk_markdown(f"# S\n\n{body}\n\n# Next\n\nsame", "https://x.org/a", 50, 10)
        repeated = [record.metadata.get("repeated_chars", 0) for record in records]
        assert any(repeated)
        rest = [record.content[n:] for record, n in zip(records, repeated, strict=True)]
        assert "\n\n".join(rest) == f"## S\n\n{body.strip()}\n\n## Next\n\nsame"
        for before, record, n in zip(records, records[1:], repeated[1:], strict=False):
            assert f"{before.content}\n\n".endswith(record.content[:n])

    def test_empty_markdown(self):
        records = chunk_markdown("", source_url="https://docs.pipecat.ai/empty")
        assert records == []

    def test_multiple_sections(self):
        md_text = "# First\n\nContent A.\n\n## Second\n\nContent B.\n\n## Third\n\nContent C."
        records = chunk_markdown(md_text, source_url="https://docs.pipecat.ai/multi")
        assert len(records) == 3
        assert "First" in records[0].content
        assert "Second" in records[1].content
        assert "Third" in records[2].content


# ---------------------------------------------------------------------------
# Unit tests: DocsCrawler
# ---------------------------------------------------------------------------


class TestDocsCrawlerIngest:
    async def test_ingest_calls_writer(self, crawler: DocsCrawler, mock_writer: AsyncMock):
        """Ingest fetches llms-full.txt and upserts records."""
        with patch.object(crawler, "fetch_llms_txt", return_value=SAMPLE_LLMS_TXT):
            result = await crawler.ingest()

        assert isinstance(result, IngestResult)
        assert result.source == "https://docs.pipecat.ai/"
        assert result.records_upserted == 5
        assert result.errors == []
        assert result.duration_seconds > 0
        mock_writer.upsert.assert_called_once()

        records: list[ChunkedRecord] = mock_writer.upsert.call_args[0][0]
        assert len(records) > 0
        for record in records:
            assert record.content_type == "doc"
            assert record.chunk_id

    async def test_ingest_produces_records_for_all_pages(
        self,
        crawler: DocsCrawler,
        mock_writer: AsyncMock,
    ):
        """Records span all pages in the llms-full.txt file."""
        with patch.object(crawler, "fetch_llms_txt", return_value=SAMPLE_LLMS_TXT):
            await crawler.ingest()

        records: list[ChunkedRecord] = mock_writer.upsert.call_args[0][0]
        source_urls = {r.source_url for r in records}
        assert "https://docs.pipecat.ai/guides/getting-started" in source_urls
        assert "https://docs.pipecat.ai/api/reference" in source_urls
        assert "https://docs.pipecat.ai/guides/telephony" in source_urls

    async def test_ingest_persists_page_title_metadata(
        self,
        crawler: DocsCrawler,
        mock_writer: AsyncMock,
    ):
        """Ingested chunks carry the page's human-readable title in metadata.

        Ingest-faithful regression: get_doc / search_docs read
        metadata["title"] and fell back to the URL path because the ingester
        never persisted it. Every chunk of a page must carry that page's title.
        """
        with patch.object(crawler, "fetch_llms_txt", return_value=SAMPLE_LLMS_TXT):
            await crawler.ingest()

        records: list[ChunkedRecord] = mock_writer.upsert.call_args[0][0]
        getting_started = [
            r for r in records if r.source_url == "https://docs.pipecat.ai/guides/getting-started"
        ]
        assert getting_started, "expected chunks for the Getting Started page"
        assert all(r.metadata.get("title") == "Getting Started" for r in getting_started)
        # Title is the page heading, never the URL path.
        assert all(r.metadata["title"] != r.path for r in getting_started)

    async def test_ingest_cleans_mintlify_tags(
        self,
        crawler: DocsCrawler,
        mock_writer: AsyncMock,
    ):
        """Mintlify tags are cleaned from record content."""
        with patch.object(crawler, "fetch_llms_txt", return_value=SAMPLE_LLMS_TXT):
            await crawler.ingest()

        records: list[ChunkedRecord] = mock_writer.upsert.call_args[0][0]
        all_content = " ".join(r.content for r in records)
        assert "<ParamField" not in all_content
        assert "<Card" not in all_content
        assert "</Card>" not in all_content

    async def test_ingest_handles_fetch_failure(self, crawler: DocsCrawler):
        """Ingest handles fetch exceptions gracefully."""
        with patch.object(
            crawler,
            "fetch_llms_txt",
            side_effect=httpx.HTTPError("timeout"),
        ):
            result = await crawler.ingest()

        assert result.records_upserted == 0
        assert len(result.errors) == 1
        assert "Failed to fetch llms-full.txt" in result.errors[0]

    @pytest.mark.parametrize("body", ["", "<html><h1>Sorry</h1></html>", "# A title\n\nno source"])
    async def test_ingest_without_a_page_is_an_error(
        self, crawler: DocsCrawler, mock_writer: AsyncMock, body: str
    ):
        """An error page that is sent with status 200 is not an update of the docs."""
        result = await crawler.ingest(prefetched_text=body)
        assert result.records_upserted == 0
        assert len(result.errors) == 1 and "No documentation pages" in result.errors[0]
        mock_writer.upsert.assert_not_called()

    async def test_ingest_handles_upsert_failure(
        self,
        crawler: DocsCrawler,
        mock_writer: AsyncMock,
    ):
        """Ingest handles upsert exceptions."""
        mock_writer.upsert.side_effect = RuntimeError("DB error")

        with patch.object(crawler, "fetch_llms_txt", return_value=SAMPLE_LLMS_TXT):
            result = await crawler.ingest()

        assert "Upsert failed" in result.errors[0]

    async def test_ingest_propagates_index_corruption(
        self,
        crawler: DocsCrawler,
        mock_writer: AsyncMock,
    ):
        """The post-write HNSW guard must abort the refresh, not become an error row."""
        mock_writer.upsert.side_effect = IncompatibleIndexFormatError(
            "/tmp/chroma", reason="corrupt persisted HNSW segment x"
        )

        with patch.object(crawler, "fetch_llms_txt", return_value=SAMPLE_LLMS_TXT):
            with pytest.raises(IncompatibleIndexFormatError, match="corrupt persisted HNSW"):
                await crawler.ingest()

    async def test_ingest_propagates_any_fatal_index_error(
        self,
        crawler: DocsCrawler,
        mock_writer: AsyncMock,
    ):
        """Ingesters code against the IndexWriter boundary's FatalIndexError,
        not one backend's concrete error type."""
        from pipecat_context_hub.shared.interfaces import FatalIndexError

        mock_writer.upsert.side_effect = FatalIndexError("writer says the index is unsafe")

        with patch.object(crawler, "fetch_llms_txt", return_value=SAMPLE_LLMS_TXT):
            with pytest.raises(FatalIndexError, match="unsafe"):
                await crawler.ingest()


class TestDocsCrawlerProtocol:
    def test_implements_ingester_protocol(self, mock_writer: AsyncMock):
        """DocsCrawler satisfies the Ingester protocol."""
        from pipecat_context_hub.shared.interfaces import Ingester

        crawler = DocsCrawler(index_writer=mock_writer)
        assert hasattr(crawler, "ingest")
        assert callable(crawler.ingest)
        # Structural subtyping check: should be assignable to Ingester
        _ingester: Ingester = crawler  # noqa: F841


class TestDocsCrawlerFetchLlmsTxt:
    class _FakeResponse:
        def __init__(
            self, request: httpx.Request, chunks: list[bytes], status_code: int = 200
        ) -> None:
            self._response = httpx.Response(status_code, request=request)
            self._chunks = chunks
            self.encoding = "utf-8"

        def raise_for_status(self) -> None:
            self._response.raise_for_status()

        async def aiter_bytes(self):
            for chunk in self._chunks:
                yield chunk

    class _FakeStream:
        def __init__(self, response: "TestDocsCrawlerFetchLlmsTxt._FakeResponse") -> None:
            self._response = response

        async def __aenter__(self) -> "TestDocsCrawlerFetchLlmsTxt._FakeResponse":
            return self._response

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            del exc_type, exc, tb
            return False

    async def test_fetch_success(self, crawler: DocsCrawler):
        """fetch_llms_txt returns text on success."""
        request = httpx.Request("GET", "https://docs.pipecat.ai/llms-full.txt")
        mock_response = self._FakeResponse(
            request,
            [b"# Page\nSource: url\n\n", b"Body"],
        )
        mock_client = AsyncMock()
        mock_client.stream = MagicMock(return_value=self._FakeStream(mock_response))
        crawler._client = mock_client

        result = await crawler.fetch_llms_txt()
        assert "# Page" in result

    async def test_fetch_error_raises(self, crawler: DocsCrawler):
        """fetch_llms_txt raises on HTTP errors."""
        mock_client = AsyncMock()
        mock_client.stream = MagicMock(
            side_effect=httpx.ConnectError("connection refused"),
        )
        crawler._client = mock_client

        with pytest.raises(httpx.ConnectError):
            await crawler.fetch_llms_txt()

    async def test_fetch_rejects_oversized_payload(self, crawler: DocsCrawler):
        """fetch_llms_txt rejects unexpectedly large responses."""
        request = httpx.Request("GET", "https://docs.pipecat.ai/llms-full.txt")
        oversized = self._FakeResponse(
            request,
            [b"x" * (_MAX_LLMS_TXT_BYTES + 1)],
        )
        mock_client = AsyncMock()
        mock_client.stream = MagicMock(return_value=self._FakeStream(oversized))
        crawler._client = mock_client

        with pytest.raises(ValueError, match="exceeded the safety limit"):
            await crawler.fetch_llms_txt()
