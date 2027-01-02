# Take the Pipecat docs from llms-full.txt only

**Status**: superseded
**Date**: 2026-02-18
**Applies to**: src/pipecat_context_hub/services/ingest/docs_crawler.py, src/pipecat_context_hub/shared/config.py
**Supersedes**: none
**Superseded by**: 20270101-versioned-builds.md
**Source plan**: docs/dev_plans/20260218-design-pipecat-context-hub.md

## Decision

`https://docs.pipecat.ai/llms-full.txt` is the only source of documentation. The hub does not crawl the docs site and does not read a mirror.

## Why

- It is the official text, on the same domain as the docs, and is updated with the site.
- It is markdown already, with clear page boundaries (`# Title` and `Source: URL`), so nothing has to be rendered or parsed from HTML.
- It is complete: 305 pages and 1.7 MB when this was decided.
- One HTTP GET replaces a crawl of hundreds of pages.

## Alternatives rejected

- **Crawling the HTML.** The site is a Mintlify single-page app. `httpx.get()` returns JavaScript shells without content and gave 0 records. A headless browser would fix that, but adds a heavy dependency (Playwright or Selenium) for text that is available without one.
- **DeepWiki** (`deepwiki.com/pipecat-ai/pipecat/`). A third-party mirror that can lag behind the official docs and fills no gap.

## Consequences

- `beautifulsoup4`, `markdownify` and the settings `deepwiki_enabled` and `deepwiki_urls` were removed.
- Mintlify's XML-like tags (`<Note>`, `<ParamField>` and others) are turned into markdown. A field keeps its name (`path`, `name`, `query`, `body` or `header`), type, default, `required` and `deprecated`, and code stays as it is.
- If Pipecat stops publishing the file, this has to be decided again. That is unlikely, because the file is a standard part of the Mintlify platform.
