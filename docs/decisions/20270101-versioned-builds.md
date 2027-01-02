# The docs come from llms-full.txt, which a versioned build reads at a pinned commit

**Status**: active
**Date**: 2027-01-01
**Applies to**: src/pipecat_context_hub/builds/*, src/pipecat_context_hub/cli_builds.py, src/pipecat_context_hub/data/hosted_sources.toml, src/pipecat_context_hub/services/index/postgres_versions.py, src/pipecat_context_hub/services/ingest/docs_crawler.py, src/pipecat_context_hub/shared/config.py
**Supersedes**: 20260218-docs-source.md
**Superseded by**: none
**Source plan**: docs/dev_plans/20261228-feature-versioned-builds.md

## Decision

The rule of 20260218-docs-source.md stays: the docs come only from `llms-full.txt`. What changes is where a versioned build reads that file: not from the website, but at a pinned commit of `pipecat-ai/docs`.

`llms-full.txt` stays the only source of documentation. `refresh` reads it from `https://docs.pipecat.ai/llms-full.txt`. `builds create` reads the same file from one commit of `pipecat-ai/docs`: of the `production` branch for a release, and of `next/pipecat` for `head`. A versioned build starts empty and holds what its lock names, one commit for the docs and for each repo. It goes live only if no source had an error and every check in `builds/checks.py` passed.

## Why

- `llms-full.txt` is the official text, complete, and already markdown with clear page boundaries.
- The website serves only today's docs. A commit can be read again years later, so the same lock gives the same records.
- The website never shows the docs for unreleased code, which `head` needs.
- `refresh` follows the website, because that is what its user reads.
- A shared hub needs more certainty than a local index. `refresh` keeps the old records of a source that failed; in a version that would mix two states.

## Alternatives rejected

- **Crawling the HTML.** The site is a single-page app that gives no text without a browser.
- **DeepWiki or another third-party mirror.** It can lag behind and fills no gap. The docs repo is no mirror: the website is made from it.
- **Saving the website's file with each build.** It could not be checked against anything later, and there is none for `head`.
- **Using `_settle_sources` for versions too.** It decides what to keep from the live build, and a version takes nothing from there.

## Consequences

- Two paths make a Postgres build live. For `refresh`, `20261231-postgres-build-per-refresh.md` holds. For a version, `Builder.run` decides and only `VersionIndexStore.publish_version` publishes: with the lock, and not if the version was frozen or built by someone else since the run read it.
- Only `hosted_sources.toml` names the sources. No lock may name others, whether it comes from a file or from the database, and its Pipecat commit has to be the one of the release tag.
- If Pipecat stops publishing the file, or stops committing it, this has to be decided again.
