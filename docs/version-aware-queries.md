# Version-Aware Queries

Part of the [Pipecat Context Hub README](README.md).

If your project targets a specific pipecat version, pass `pipecat_version` to
get results scored for compatibility:

```
search_examples("TTS pipeline", pipecat_version="0.0.96", domain="backend")
search_api("DailyTransport", pipecat_version="0.0.96")
```

Results are annotated with `version_compatibility`: `"compatible"`,
`"newer_required"`, `"older_targeted"`, or `"unknown"`. Use
`version_filter="compatible_only"` to exclude results requiring a newer version.

Framework source (`search_api`, `get_code_snippet`) is `"compatible"` if your version is the indexed
release or later. If yours is older, it is `"unknown"` and is not excluded, because the index holds one
release and does not know when an API was added; `pipecat_version_pin` names that release. An index
of the default branch (`head`) past the last release has no version for framework source.

Code of any other repo has the version that the repo asks for: the `pipecat-ai` requirement in the
nearest `pyproject.toml` or `requirements.txt`, from the directory of the file up. An example file
without one has the `@pipecat-ai/client-js` version in the nearest `package.json` that asks for it,
from the directory of the example up. A `package.json` below that directory, such as
`client/package.json`, is not read. A requirement with an environment marker, such as
`; python_version < '3.10'`, does not count, because the index does not know your environment. A
result is `"newer_required"` if your version is below what the requirement allows, and
`"older_targeted"` if it is above, which takes an upper bound or an exact version: a lower bound
such as `>=1.19.0` never gives it.

The framework repo is indexed at its newest release tag (`latest`), which
re-resolves on every refresh — a plain incremental `refresh` picks up a new
release without `--force`, also if its tag is on a commit that is indexed already.
Prereleases are skipped unless the repo has nothing else.

After a pipecat upgrade, though, prefer `refresh --force`. A new release replaces
the framework repo's records, and Chroma only marks deleted vectors dead: the
persisted graph keeps them and never reuses their slots, so each plain refresh
that replaces records leaves the graph larger than the live corpus. Only a
`--force` refresh compacts it (it re-ingests every source, so it is slower).
Skipping it is safe: queries stay correct and only the graph file is oversized.

That default keeps the framework aligned with the rest of the index: the docs
site publishes from a release-time promotion, and the example repos depend on
released wheels. A default-branch framework checkout would be the only source
contributing unreleased APIs. `search_api` and `get_code_snippet` return those as
`"unknown"`, so nothing says that your release lacks them. The examples of that
checkout are labelled with the last release before it, and read as `"compatible"`
to a caller running that release. Only a tag that is a version counts as a release.

Pin a different version, or ask for the default branch, with
`--framework-version`:

```bash
uvx pipecat-ai-context-hub refresh --framework-version v0.0.96
uvx pipecat-ai-context-hub refresh --framework-version head    # or `main`
# or via env var:
PIPECAT_HUB_FRAMEWORK_VERSION=v0.0.96 uvx pipecat-ai-context-hub refresh
```

Use `head` when you are working against unreleased framework code — developing
Pipecat itself, or building on a feature that has not shipped yet.

A tag that does not exist fails the refresh immediately with exit 1, listing
the newest tags that do — the pin is resolved before any indexing work, so a
typo costs a second rather than a full crawl. A *transient* clone failure is
treated differently: it is logged as a warning and the remaining repos are
still indexed, so one flaky source cannot fail the whole refresh.

Note that a pin applies only to the framework repo (`pipecat-ai/pipecat`).
The examples, flows, and client SDK repos always track their default branch,
and docs come from the live `docs.pipecat.ai`, which is unversioned.
