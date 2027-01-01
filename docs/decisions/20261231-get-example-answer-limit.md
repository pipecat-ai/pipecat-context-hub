# A get_example answer has at most 50,000 characters, read in steps

**Status**: active
**Date**: 2026-12-31
**Applies to**: src/pipecat_context_hub/services/retrieval/example_file.py, src/pipecat_context_hub/shared/response_finish.py, src/pipecat_context_hub/shared/staleness.py, src/pipecat_context_hub/shared/corpus_hint.py, src/pipecat_context_hub/shared/types.py
**Supersedes**: none
**Superseded by**: none
**Source plan**: docs/dev_plans/20261230-fix-get-example-full-file.md

## Decision

A whole `get_example` answer, notes included, has at most 50,000 characters, counted as escaped JSON. The limit is a constant. A longer file comes as an excerpt of whole lines, and the agent reads on with `line_start`, from `line_end + 1`.

## Why

- Claude Code moves an MCP result of more than 50,000 characters to a file, and its default maximum is 25,000 tokens (read on 2026-12-30; the limits of other clients were not checked).
- Reading in steps lets the agent choose how much of its context a file gets.
- The notes are added after the tool and escape every character that is not ASCII, which can make a text six times as long. Counting anything but the escaped form would break the limit.

## Alternatives rejected

- **Raising the limit with `maxResultSizeChars`.** It works in one client, and the largest file would fill about 120,000 tokens.
- **A setting.** Nobody has asked for one.

## Consequences

- 2,000 characters are kept free for the staleness footer and the corpus hint. A new or longer note has to fit there, or the split changes with it.
- 110 of 3,996 measured files come as an excerpt, 89 of them also without the README.
- Above line 1 the README is left out, so that it is not sent with every step.
- Accepted: a path of thousands of bytes can push an answer slightly over the limit.
