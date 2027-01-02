# MCP Tools

Part of the [Pipecat Context Hub documentation](README.md). For terminal usage, see the [CLI guide](cli.md).

| Tool | Use when... |
|------|-------------|
| `search_docs` | "How do I ...?" — conceptual questions, guides, configuration |
| `get_doc` | Retrieve a specific doc page by ID or path (e.g. `/api-reference/server/frames/system-frames.md`) |
| `search_examples` | "Show me an example of ..." — find working code by task or component |
| `get_example` | Retrieve the source file that a `search_examples` hit comes from (see below for long files) |
| `search_api` | Class definitions, method signatures, frame types, inheritance |
| `get_code_snippet` | Get targeted code by symbol name, intent, or file path + line range |
| `check_deprecation` | Verify whether a pipecat import path is deprecated or removed (supports `version` (CLI `--at-version`) for lifecycle at a specific version; a bare member name returns a hint with `candidates`, see below) |
| `get_hub_status` | Index health, reranker runtime state, record counts, framework version, commit SHAs, repo coverage (`indexed_repos`, `configured_no_records`, `catalog_groups_not_indexed`), and for a [versioned build](cli.md#versioned-builds) which version it is and when it was last compared with its sources (`index_version`, `index_version_checked_at`) |

`get_example` returns one file, the one of the hit; `metadata.key_files` names others of the
example, at most 20, as paths from the repo root, like `path` (an index from before this rule can
hold more until a `refresh --force`). In `files[0].content` a NUL character of the file is a space,
and `files[0].scope` says what it holds:

- `full_file`: the whole file.
- `excerpt`: lines `line_start` to `line_end` of `total_lines`. An answer has at most 50,000
  characters, so a long file comes as the lines around the match. To read on, call again with
  `line_start` (CLI `--line-start`) set to `line_end + 1`, until `line_end` equals `total_lines`;
  start with 1 to read all of it. Above 1 the README is left out. If `line_truncated` is true,
  line `line_start` alone is too long, and `content` has only a part of it: from the indexed chunk on, or
  from its start if you asked for that line. The next lines follow if the rest of it fits.
- `chunk`: only the indexed chunk. The file could not be rebuilt from the index, or the ID is not
  one of example code. `evidence.unknown` says why.

`citation.line_range` gives the lines of the indexed chunk, without its overlap with the chunk before
it; the search can have matched in that overlap. `capability_tags` has the same tags as in
`search_examples`; `metadata.capabilities` is always empty here. Of `capability_tags`,
`metadata.key_files` and `detected_symbols` only the first 100 are returned, in at most 8,000
characters each (`detected_symbols` is empty for now, because the index does not hold any),
or less if a very long path leaves too little room for the file. Only an index from before the limit
of 20 has more than 100 `key_files`. A `citation.section`,
`metadata.foundational_class` or `files[0].language` of more than 500 characters is cut and ends
with `…`. These character limits, and the 50,000 of an answer, count text as it is escaped in JSON: a
line end or a quote takes two, a character that is not ASCII six, or twelve like most emoji. Such text
can be cut although it looks shorter than the limit. `readme_truncated` says that the README
was cut to leave room for the file; `include_readme=false` (CLI `--no-readme`) leaves it out. For
more lines of an example use `line_start` here, not `get_code_snippet` with a `path`: the line
numbers that it has for example code can be wrong in files with more than one chunk.

All search results include an **EvidenceReport** with confidence scores,
source-grounded facts, unresolved questions, and suggested follow-up queries.

A search response may also carry a top-level **`corpus_hint`** when the query
names a [repo catalog](https://github.com/pipecat-ai/pipecat-context-hub/blob/main/docs/configuration.md#repo-catalog) group whose repos are not indexed: it
lists the missing repos and the `repos add` / `refresh` commands that would add
them. An alias matches whole words, including the words of a CamelCase or
snake_case identifier (`TavusVideoService`, `aws_bedrock`). The text checked is
`query` for `search_docs` and `search_examples`; `query`, `class_name` and
`module` for `search_api`; and `symbol`, `intent`, `class_name` and `module` for
`get_code_snippet`. The key is absent when no hint applies, and the hint does
not depend on result confidence. The one-shot CLI prints its generic stderr
poor-results hint only when there is no `corpus_hint`. `serve` reads configured and tainted repos
once at startup, so restart it after `repos add` / `repos remove`.

### Filters

`search_examples` supports filters to narrow results:

- `domain` — `"backend"` (Python), `"frontend"` (JS/TS), `"config"`, `"infra"`
- `language` — `"python"`, `"typescript"`
- `repo` — filter by GitHub repo slug
- `tags` — filter by capability tags

`search_api` supports filters for framework internals:

- `module` — module path prefix (e.g. `"pipecat.services"`)
- `class_name` — class name prefix (e.g. `"DailyTransport"`)
- `chunk_type` — `"method"`, `"function"`, `"class_overview"`, `"module_overview"`, `"type_definition"`
- `yields` — methods that yield a specific frame type
- `calls` — methods that call a specific method

### Multi-Concept Queries

Use ` + ` or ` & ` to search for multiple concepts at once:

```
search_docs("TTS + STT")
search_examples("idle timeout + function calling + Gemini")
search_api("BaseTransport + WebSocketTransport")
```

Each concept is searched independently and results are interleaved for balanced
coverage.

### `check_deprecation` bare names and `candidates`

A name that matches no registry symbol exactly but names deprecated members returns no verdict and lists them; query one of the listed symbols.

A response carries two keys, `candidates` and `candidates_total`, that are `null` unless the lookup found members to list (a hint, or an exact bare key with same-named siblings). `status: null` has two meanings: with `candidates` set it is a **hint** (the name matched no registry symbol, `deprecated: false`, and `note` says so); with only a `note` it is an unloadable deprecation map (run `refresh`). Each candidate has `symbol` (qualified), `kind`, `status`, `deprecated_in`, `removed_in` and `replacement`. At most 10 are returned; `candidates_total` is the full count. An exact bare key (for example `InputParams`) keeps its own verdict and lists other members of the same name as candidates. A bare subject that another module's record shadows is not listed as a member, so no hint reveals the second record. A dotted miss hints only for a class-like owner (an uppercase initial, optionally after leading underscores, as in `_Base`) when every owner of the member name fits in the candidate list (one to 10 owners); a dotted miss with a lower-case owner, or a name with more than 10 owners (a parameter-style name such as `model`), stays `current`. A dotted hint's `note` names the other owner(s) and says the queried symbol is deprecated only if its class inherits the member. A dotted miss (not under a registry key, which keeps its verdict) with any segment that is not a plain identifier (an empty segment from a leading, trailing or doubled dot, surrounding whitespace, `()`, a hyphen, a Python keyword) matches nothing and stays `current`, as does an empty name. Current module paths stay `current` because package segments are lower-case; a dotted name whose owner is uppercase-initial and whose member name has one to 10 owners is read as a member reference and hinted.

## Version-Aware Queries

Pass `pipecat_version` to `search_examples`, `search_api` or `get_code_snippet` to get
results scored for compatibility with your project's pipecat version; results carry
`version_compatibility`. Details, filters and examples:
[Version-Aware Queries](https://github.com/pipecat-ai/pipecat-context-hub/blob/main/docs/version-aware-queries.md).
