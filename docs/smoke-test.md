# Pre-Merge Live MCP Smoke Test

The checklist referenced from [AGENTS.md](../AGENTS.md#pre-merge-live-mcp-smoke-test): run it against the live local index before merging a PR that touches retrieval, tool handlers, index backends, or types. Item numbers are cited from tests and scripts; append new items rather than renumbering.

1. `get_hub_status()` — returns a non-empty index and a recent
   `last_refresh_at`, so smoke-test failures are not caused by a stale or empty
   local corpus
2. `get_doc(path="/api-reference/server/frames/system-frames.md")` — returns
   full multi-chunk page (not a single 500-char chunk), confidence 1.0
3. `get_doc(path="/api-reference/server/frames/system-frames.md", section="StartFrame")`
   — returns only the StartFrame section from the assembled page
4. `get_doc(doc_id=<id from a search_docs result>)` — returns non-empty content
   and is not `Not Found`
5. `get_doc(path="")` and `get_doc(doc_id="")` — both raise validation errors
6. `get_doc(doc_id="", path="/api-reference/server/frames/system-frames.md")` —
   falls back to the path lookup and returns the assembled page
7. `search_api("send_dtmf", class_name="DailyTransport")` — returns
   `DailyTransportClient.send_dtmf` (prefix match)
8. `search_examples("TTS pipeline", domain="backend")` — returns hits with
   backend-style example paths, not unrelated frontend/client files
9. `search_docs("TTS + STT")` — multi-concept returns hits for both concepts
10. `list_tools()` — `get_doc` mentions path lookup, and `get_code_snippet` /
    `search_api` describe `class_name` as a prefix match and list
    `type_definition` in chunk_type
11. `search_api("DialoutSendDtmfSettings", chunk_type="type_definition")` —
    returns the Daily SDK dict schema with field keys
12. `search_api("send_dtmf settings")` — returns method signatures.
    Note: `DialoutSendDtmfSettings` type_definition does not yet surface
    in mixed queries via embedding similarity alone. Use
    `chunk_type="type_definition"` for direct lookup.
13. `get_code_snippet(symbol="CallClient.send_dtmf")` — returns method
    signature with `related_type_defs: ["DialoutSendDtmfSettings"]` linking
    to the dict schema
14. `search_api("PipecatClient")` — returns TS hits from
    `pipecat-ai/pipecat-client-web` (not only Python module overviews)
15. `search_api("WebSocketTransport")` — returns TS class extending
    `Transport` from `pipecat-ai/pipecat-client-web-transports`
16. `search_api("RTVIEvent")` — returns TS type/enum from
    `pipecat-ai/pipecat-client-web`
17. `search_api("VoiceVisualizer React component typescript")` — returns TS
    React component from `pipecat-ai/pipecat-ui` or `pipecat-ai/pipecat-client-web`
    (pipecat-ui's equivalents are `audio-visualizer-radial` /
    `audio-visualizer-wave` under `packages/registry/src/components/`).
    Also try bare `search_api("VoiceVisualizer")` — currently requires the
    qualifier to rank above Python hits, but should improve as retrieval
    quality improves (cross-encoder, corpus weighting). If the bare query
    starts passing, that's a positive signal.
18. `search_api("PipecatClientOptions")` — a bare query may rank
    `PipecatClientOptions`-referencing method/const chunks (e.g.
    `MediaManager.setClientOptions`, `Transport.initialize`) ahead of the
    interface declaration itself — expected per the bare-query note below,
    not a blocker. Use `chunk_type="class_overview"` (test 26) for the
    reliable check that the TS interface from `pipecat-ai/pipecat-client-web`
    is indexed. (Note: `search_api` hits don't carry a `language` field —
    that's only on `get_code_snippet`/`get_example` results.)
19. `search_api("SmallWebRTCTransport")` — returns TS hits from
    `pipecat-ai/pipecat-client-web-transports` or `pipecat-ai/pipecat-ui`
20. `search_docs("pipecat-client-ios")` — returns at least one hit from an
    iOS SDK repo (README fallback for zero-code-chunk repos). Also re-run it
    after a plain `refresh` that re-crawled the docs (upstream `llms-full.txt`
    changed, so `refresh` logs a docs crawl) while that repo was skipped as
    unchanged: the hit must survive the re-crawl (#146 — it used to delete
    README-fallback chunks along with the docs-site records).
21. `search_api("PipecatClientProvider")` — a bare query may rank other
    files that merely *import* `PipecatClientProvider` (e.g.
    `PipecatAppBase`, Ladle story `Provider` consts) ahead of the actual
    definition — same bare-query ranking behavior as test 18, extended to
    `chunk_type="function"` (const/arrow-component exports), not previously
    called out below. For the reliable check that the const export from
    `pipecat-ai/pipecat-client-web` is indexed with its full arrow-function
    body (not truncated at the parameter list), use
    `search_api("PipecatClientProvider", chunk_type="function")` (at the default
    `limit` the definition is in the top 3; test 52 pins why) or
    `get_code_snippet(symbol="PipecatClientProvider")`, which returns it as
    the top hit.
22. `search_api("SmallWebRTCTransport", class_name="SmallWebRTCTransport")` —
    returns TS class from `pipecat-ai/pipecat-client-web-transports` (verifies
    nested-package TS detection for `pipecat-prebuilt`, formerly
    `small-webrtc-prebuilt` — renamed in PR #67)
23. `search_api("connect", class_name="PipecatClient")` — returns TS method
    chunk with `method_signature` from `pipecat-ai/pipecat-client-web`
    (Phase 2 tree-sitter method extraction)
24. `search_api("initialize", class_name="Transport")` — returns TS abstract
    method from `pipecat-ai/pipecat-client-web` (verifies abstract method
    extraction and no _MIN_METHOD_LINES filtering)
25. `search_api("WebSocketTransport", chunk_type="class_overview")` — returns
    the TS class declaration (not just method chunks). Verifies class-level
    chunks still rank when method extraction adds many per-class hits.
26. `search_api("PipecatClientOptions", chunk_type="class_overview")` —
    returns the TS interface declaration from `pipecat-ai/pipecat-client-web`.
    Same ranking-stability check as test 25.
27. `get_code_snippet(symbol="PipecatClient.connect")` — returns the TS
    method snippet with full `method_signature` (end-to-end symbol lookup
    for TS method chunks, not just search_api ranking)
28. `search_api("connected", class_name="PipecatClient")` — returns the TS
    getter chunk from `pipecat-ai/pipecat-client-web` (verifies getter
    extraction — a separate code path from regular methods)
29. `search_api("constructor", class_name="PipecatClient")` — returns the
    constructor chunk with full signature `(options: PipecatClientOptions)`

Note on bare TS symbol queries (e.g., `search_api("WebSocketTransport")`
without `chunk_type` or `class_name` filters): after Phase 2 method
extraction, method/getter chunks may rank ahead of the class declaration.
This is expected — don't treat "class is not top result" as a hard blocker.
Use `chunk_type="class_overview"` (tests 25-26) when class-level ranking
matters. The same behavior extends to const/arrow-function exports
(`chunk_type="function"`, test 21): files that merely *reference* or
*import* a symbol can outrank its actual definition. When a bare query's
top hit looks wrong, don't conclude the symbol is unindexed — retry with
the matching `chunk_type` filter or `get_code_snippet(symbol=...)` before
treating it as a regression (frozen from a live false-positive during the
2026-08-06 report-hint parity smoke run, where tests 18/21 were initially
misdiagnosed as ranking misses before the filtered/symbol-lookup form
confirmed both were indexed correctly).

30. `search_examples("TTS pipeline", pipecat_version="0.0.95", domain="backend")`
    — no hit is `compatible`: pinned hits are `newer_required` (framework
    examples pin the indexed release, and community examples pin `>=0.0.98` /
    `>=1.0.0` — all newer than the queried 0.0.95). A repo with no pipecat pin
    (e.g. `pipecat-ai/pipecat.ai-agents`) scores `unknown`, so expect a few of
    those. The score only annotates; it does not re-rank, so the order matches
    test 33 (relevance noise on a generic query like this is accepted — see the
    Review Checklist in AGENTS.md).
31. `search_examples("TTS pipeline", pipecat_version="0.0.110", domain="backend")`
    — mixed by pin: framework `pipecat`/`pipecat-examples` hits pin `1.3.0` so
    they score `newer_required` at 0.0.110; sub-1.0 community pins (e.g.
    finchvox `>=0.0.98`) score `compatible`. (Pre-PR-#67 this returned all
    `compatible` when the framework still pinned 0.0.x.)
32. `search_examples("TTS pipeline", pipecat_version="0.0.110",
    version_filter="compatible_only", domain="backend")` — no
    `newer_required` hits pass through the filter
33. `search_examples("TTS pipeline")` (no version) — all hits have
    `version_compatibility: null`

New-source coverage (repos added in PR #67 — guards against a future
re-index silently dropping them):

33a. `search_api("FlowsFunctionSchema")` — top hit is from
    `module_path: pipecat.flows.types` with `is_dataclass: true` (confirms the
    in-framework flows package is indexed and its Python AST / dataclass
    extraction works). No hit should come from the legacy `pipecat_flows.*`
    module path: the standalone `pipecat-ai/pipecat-flows` repo is archived
    (flows merged into `pipecat-ai/pipecat` in 1.5.0) and was dropped from
    the default sources, so a `pipecat_flows` hit means stale records survive
    from before the drop — run `refresh --prune` to remove them.
33b. `search_api("set_node", class_name="FlowManager")` — returns
    `FlowManager.set_node_from_config` from `pipecat.flows.manager` (verifies
    `class_name` prefix filtering against a flows class)
33c. `search_examples("flow manager conversation node", domain="backend")` —
    top hits come from `repo: pipecat-ai/pipecat` under `examples/flows/`
    (e.g. `examples/flows/warm_transfer.py`), confirming the flows example
    set is indexed from the framework repo and domain-filtered

New-source coverage (repo added in PR #74 — guards against a future re-index
silently dropping it):

33d. `search_api("RNDailyTransport")` — top hits are from
    `class_name: RNDailyTransport` in
    `pipecat-ai/pipecat-client-react-native-transports`
    (`transports/daily/src/transport.ts`), confirming the React Native
    transports repo is indexed and tree-sitter TS extraction produced real
    source chunks. `search_api("RNSmallWebRTCTransport")` likewise returns the
    `RNSmallWebRTCTransport` class. (`pipecat-cli` is intentionally NOT a
    default — its CLI usage is covered by `docs.pipecat.ai`; do not add a
    smoke assertion expecting `pipecat-ai/pipecat-cli` source chunks.)
**Deprecation canaries are registry-backed (PR #85).** Items 34–37 and 45–48
read pipecat's machine-readable registry
(`scripts/deprecations/deprecations.json`), not release-note prose — so **no `gh`
auth is required** and the old release-note prerequisite is gone. One consequence
of the registry model: it only carries symbols that **still exist** in the indexed
pipecat source with an active `.. deprecated::` / `@deprecated` marker. A symbol
that has already been *removed* is absent from `deprecations.json` — but as of PR
#88 the hub also merges pipecat's sibling `removals.json` ledger (when present),
so a removed symbol reports `status: "removed"` with its `removed_in` and a
migration note rather than `deprecated: false`. `check_deprecation` also accepts an
optional `version` (defaulting to the indexed framework version) and returns a
`status` of `current` / `deprecated` / `removed` evaluated at that version. Until
upstream ships a populated `removals.json`, the merge is a no-op and removed
symbols still read `deprecated: false` (i.e. *unknown*). Exact symbols below track
the indexed pipecat version; re-verify against the current registry if they drift.

34. `check_deprecation("pipecat.services.grok.llm")` — `deprecated: true`,
    `kind: "module"`, `relation: "move"`,
    `replacement: "pipecat.services.xai.llm"`, `deprecated_in: "0.0.108"`.
    `check_deprecation("pipecat.services.grok.llm.GrokLLMService")` — also `true`
    (forward-prefix: a symbol nested under the deprecated module).
35. `check_deprecation("ResampyResampler")` — `deprecated: true`, `kind: "class"`,
    `relation: "use_existing"`, `replacement: "SincAudioResampler"` (it was
    `SOXRAudioResampler` until pipecat deprecated that class in 1.16.0). The
    fully-qualified
    `pipecat.audio.resamplers.resampy_resampler.ResampyResampler` resolves
    identically (dual keying: bare subject + `<module>.<subject>` alias).
36. `check_deprecation("DailyTransport")` — `deprecated: false` (current API).
37. `check_deprecation("PipelineTask")` — `deprecated: true`,
    `replacement: "PipelineWorker"`, `deprecated_in: "1.3.0"`,
    `removed_in: "2.0.0"`. `check_deprecation("PipelineRunner")` — `true`,
    `replacement: "WorkerRunner"`.
38. `get_hub_status()` after `refresh --framework-version v0.0.96` — response
    includes `framework_version: "v0.0.96"` (confirms pinned version persisted
    and surfaced)
38a. `get_hub_status()` after a plain `refresh` (no pin) — `framework_version` is
    `"latest"`, `indexed_framework_version` is the newest release number (e.g.
    `"1.6.0"`) and `indexed_framework_commits_ahead` is `0`. A pin other than
    `latest` reaching the index from a no-flag refresh is the regression.
38b. `get_hub_status()` after `refresh --framework-version head` —
    `framework_version` is `"head"`, `indexed_framework_version` is a release
    number and `indexed_framework_commits_ahead` is an integer. Cross-check both
    against `git describe --tags --long --match 'v[0-9]*'` in
    `~/.pipecat-context-hub/repos/pipecat-ai_pipecat`: `v1.6.0-55-g1ad34dd98`
    must yield `("1.6.0", 55)`. The hub ignores tags that name no release, and
    without `--match` git can answer with one of those. Confirms the index
    records the revision it was actually built from, not just an operator's
    pin — a `null` `indexed_framework_version` after a successful pipecat ingest
    is the regression.
    Run it on a fresh copy of the index (`PIPECAT_HUB_DATA_DIR`, with
    `PIPECAT_HUB_DATABASE_URL=` and `PIPECAT_HUB_CONFIG_FILE=` blank) with no other
    hub process open. Exit 139 (SIGSEGV in `chromadb_rust_bindings`) is the
    known, probabilistic Chroma 1.5.x family (see
    `docs/dev_plans/20261014-fix-index-write-guards.md`; upstream chroma#7510),
    seen on 2026-10-16 right after the delete-and-re-add of the pipecat records
    in a 38 → 38a → 38b sequence; a re-run on the same index and on a fresh copy
    both exited 0. A crashed refresh leaves the vector and keyword halves out of
    step; a plain `refresh` repairs it, and `refresh --force --reset-index` is
    the fallback.
39. `refresh --framework-version nonexistent-tag-xyz` — exits **1** in ~1s
    with `Error: --framework-version 'nonexistent-tag-xyz': Tag '…' not found
    in repository. Available tags (latest 5): [...]`. The pin is validated
    before the docs crawl, so nothing is indexed and no metadata is written —
    read `index_metadata` and confirm `framework_version` and
    `last_refresh_at` still hold their previous values. `--framework-version
    'bad tag!!'` exits 1 the same way with `Invalid tag format`. The tolerant
    path must stay tolerant: a *transient* clone failure (network/auth/disk)
    is still a warning with exit 0 and the other repos still indexed — the
    split is `TagNotFoundError` (invalid input) vs everything else.
40. `uv run pipecat-context-hub serve` — startup `INFO` log line
    `pipecat-context-hub vX.Y.Z starting: data_dir=<path> total=N counts_by_type={code=N,doc=N,source=N}`
    appears with non-zero `total` (confirms version banner, index-populated
    state, and content-type counts are observable from the MCP trace)
41. `PIPECAT_HUB_RERANKER_ENABLED=0 uv run pipecat-context-hub serve` — startup
    `WARNING` log line `Reranker disabled at startup: reason=config_disabled
    configured_model=…` appears.

    For `reason=not_cached`, point HF at an empty cache rather than naming a
    bogus model: `HF_HOME=$(mktemp -d) uv run pipecat-context-hub serve`. The
    warning must report `reason=not_cached` and name the probed path in the
    remediation hint (`checked HF cache: /…/hub`), and `get_hub_status` must
    report `reranker_disabled_reason: "not_cached"` with `reranker_model: null`.
    An unknown `PIPECAT_HUB_RERANKER_MODEL` does **not** reach this path — the
    allowlist in `RerankerConfig.effective_model` intercepts it first and falls
    back to the default with its own warning, so the reranker ends up enabled.
    (The cache probe looks for `onnx/model.onnx`; a cache holding only
    `config.json` — the shape left by the pre-ONNX backend — must read as
    not-cached. Pinned by `tests/unit/test_onnx_backend.py`.)
42. **Orphan-watchdog smoke test** — spawn `serve` from a shell, note the
    PID, then `kill -9` the shell (or close the terminal). The orphaned
    `serve` process must exit on its own within ~5s. Confirm with
    `pgrep -fl pipecat-context-hub` — no stale entry should remain.
    A direct-parent launch logs `Shutting down: parent_died original_ppid=N
    current_ppid=1`; an `uv run` launch uses the grandparent watchdog and
    logs `Shutting down: client_died ...` instead.
43. **Idle-timeout backstop smoke test** — exercises the idle watchdog
    in its explicit-override mode (since the default idle timeout is now
    auto-disabled under `uv run`, where the grandparent watchdog covers
    client death). Launch with
    `PIPECAT_HUB_IDLE_TIMEOUT_SECS=10 uv run pipecat-context-hub serve`
    and leave the stdio transport unused for >10s. The process must
    exit on its own and log `Shutting down: idle_timeout idle_seconds=N
    timeout_seconds=10` at INFO. Confirms an explicitly-configured idle
    backstop still fires.
43b. **Grandparent-death watchdog smoke test (`uv run` headline path)** —
    confirms the hub exits when its real client dies even though `uv`
    lingers. Without setting `PIPECAT_HUB_IDLE_TIMEOUT_SECS` (so smart-idle
    disables the idle backstop), launch `uv run pipecat-context-hub serve`
    from a parent process you then kill, keeping the hub's stdin open (so
    EOF can't be the cause). The hub must exit within ~`PARENT_WATCH_INTERVAL`
    and log `Shutting down: client_died ...` at INFO — not `idle_timeout`.
    Automated equivalent:
    `uv run pytest tests/integration/test_serve_lifetime.py::test_uv_run_client_death_exits_via_grandparent_watchdog`.
44. **Model pre-warm smoke test** — `uv run pipecat-context-hub serve`
    logs `Embedding model pre-warmed in <N>s` at INFO (and
    `Cross-encoder pre-warmed in <N>s` when the reranker is enabled
    and cached). Then re-run with `PIPECAT_HUB_WARMUP=0 uv run
    pipecat-context-hub serve` — the pre-warm lines must be absent
    and replaced by `Model pre-warm skipped: PIPECAT_HUB_WARMUP=0`.
    Confirms the first-query cold-start fix is active on boot and the
    opt-out escape hatch works. Older Windows CPU measurements once showed
    30-130s cold loads; that is historical context only. The current Windows
    contract is package/path smoke, while populated index operations
    (including serve and pre-warm) fail closed. The ONNX backend loads in
    under a second on supported POSIX hosts, so pre-warm is now an
    optimisation rather than a necessity. Run this smoke on POSIX only.)
45. **`location` surfaced (PR #85).** A `deprecated: true` response carries a
    `location` field as `path/to/file.py` (relative to the pipecat repo
    root) pointing at the file holding the deprecation marker — e.g. `ResampyResampler` →
    `pipecat/audio/resamplers/resampy_resampler.py`. Lets an agent locate the
    definition. The consumer is format-agnostic: registries that still carry a
    `:line` suffix (older pipecat) are passed through unchanged. `null` for older
    pipecat versions whose registry predates the field, or when not deprecated.
46. **Forward-prefix only — ancestors are never flagged.**
    `check_deprecation(symbol="pipecat.services")` and
    `check_deprecation(symbol="pipecat")` — both `false`, even though the
    descendant module `pipecat.services.grok.llm` is deprecated. Reporting a
    current ancestor package as deprecated (with some descendant's replacement)
    is the worst failure mode this tool has; the `check()` reverse-prefix branch
    was removed in PR #85 precisely to prevent it.
47. **Owner-of-member must stay `false`.** A class whose *member* (method,
    parameter, or nested class) is deprecated must not itself be flagged. Because
    the registry keys members as `Class.member`, a bare `Class` query does not
    forward-prefix-match. All `false`: `check_deprecation(symbol="GladiaSTTService")`,
    `check_deprecation(symbol="OpenAILLMService")` (each owns only deprecated
    params), and the current module
    `check_deprecation(symbol="pipecat.services.openai.llm")`.
48. **Current-API false-positive canaries.** `check_deprecation` must return
    `deprecated: false` for stable, current classes:
    `check_deprecation(symbol="Pipeline")`,
    `check_deprecation(symbol="CartesiaTTSService")`, and
    `check_deprecation(symbol="SileroVADAnalyzer")` — all `false`. A false
    positive here (current API flagged deprecated) is the worst failure mode this
    tool has; these version-independent classes are a regression canary.

    **Runnable smoke:** `uv run python scripts/smoke_check_deprecation.py`
    exercises the CURRENT (expect `false`) and DEPRECATED (expect `true`) canary
    sets against the **live local index** (requires a prior `refresh`; not part of
    the pytest gate). Exit 0 = all canaries pass. (The pre-registry "Gap D /
    replacement-kept" residuals are resolved by the registry — there is no longer
    a `--known-gaps` mode.)

    **Removal-history smoke:** `uv run python scripts/smoke_check_removals.py`
    covers the version-aware lifecycle (PR #88): it builds a map from the real
    `deprecations.json` and merges a *synthetic* `removals.json` (upstream's is
    still empty/dormant) to assert the REMOVED lifecycle, the safety invariant (an
    active deprecation never reports `removed` past its announced version), and the
    bare-key clobber guard. It does not mutate the persisted map.

49. `get_doc(path="/api-reference/server/frames/system-frames.md")` — response
    `sections` field is a **non-empty list** (regression canary for the always-empty
    sections bug fixed in PR #83). Each entry in `sections` must round-trip:
    passing `section=<title>` should narrow the page to that section's content
    without returning `null` or the full page.

50. **MCP `initialize` instructions carry the self-report guidance.** Reconnect
    an MCP client to `serve` and inspect the `initialize` response's
    `instructions` field: it must still tell the connecting agent to suggest
    filing at `.../issues/new?template=retrieval-quality.yml` on persistent
    `low_confidence`/zero-hit results, and at
    `.../issues/new?template=bug-report.yml` when `get_hub_status` reports
    `reranker_disabled_reason` of `not_cached` or `load_failed` (explicitly
    **not** for `config_disabled`, a supported operator choice). For
    `not_cached` specifically, the instructions tell the agent to suggest
    `pipecat-context-hub refresh` (self-service — downloads the model)
    *before* the bug-report URL, mirroring the CLI's remediation-first
    wording — and, since this `serve` process resolved its reranker state
    once at startup and does not re-probe the model cache while running,
    the instructions also tell the agent that the underlying server process
    must actually be restarted after `refresh` completes before re-checking
    `get_hub_status` — a client-side reconnect that reuses the same running
    process will not help (Codex adversarial review round 6: a bare
    "restart or reconnect" pairing was ambiguous, since some MCP hosts keep
    the process alive across a logical reconnect); re-checking on the same
    connection, or on a reconnect that didn't restart the process, still
    reports `not_cached`. For `load_failed`, the initialized client shares the full
    `get_hub_status` response and startup logs before suggesting a bug report.
    A non-zero boot exit happens before MCP initialization, so the instructions
    instead tell the agent to follow the remediation in startup stderr first
    (`refresh` for an empty index or an interrupted compaction, `refresh --force`
    for a lost vector collection beside keyword records — plain `refresh`
    refuses that state — or `refresh --force --reset-index` for an
    unreadable/incompatible index or a missing, empty or corrupt keyword
    index), reconnect, and request `get_hub_status`
    only after initialization succeeds. This is
    advisory text for the connecting agent, not a code path triggered by an
    exception — it only reaches clients that speak MCP (`serve`). The
    one-shot CLI (`cli_query.py`, `cli.py`) has no agent-in-the-loop to hand
    advisory text to, so it gets the equivalent guidance directly on stderr
    instead, sourced from the same `shared/support_links.py` constants —
    see CLI query smoke items 5 and 9 below. Unit-side counterpart:
    `tests/unit/test_server.py::TestServerInstructions`. E2e counterpart
    (real `serve` subprocess, real stdio `initialize` round-trip, no
    mocks): `tests/integration/test_report_hint_e2e.py::
    test_mcp_initialize_delivers_report_hint_instructions` — guards against
    a regression where the source-level wiring (`instructions=...` passed
    to `create_server`) stays intact but delivery on the wire breaks (e.g.
    an MCP SDK kwarg rename).

51. **Persisted graph corruption / first-search crash (2026-10-04).** The exact
    failed query was `search_docs("TTS + STT")`: initialize/status succeeded,
    then Chroma 1.5.9 SIGSEGVed loading the vector graph and MCP returned
    `Transport closed`. Single-concept docs/API queries failed too. On a healthy
    index, repeat the exact query and then status on the same connection. With
    an oversized persisted HNSW `link_lists.bin`, fresh `serve`, `status` and
    CLI `search-docs "TTS + STT"` must instead exit **2 before initialization**,
    with `corrupt persisted HNSW` and `refresh --force --reset-index` on stderr
    and empty stdout. The probe must not change index files or run recovery.
    Regressions: `tests/unit/test_hnsw_validation.py` freezes the real header
    and logical file size; `tests/integration/test_report_hint_e2e.py` freezes
    the query against synthetic corruption. This bounded size check does not
    prove all persisted graph data is healthy.

52. **Ranking does not depend on `limit` (2026-10-16).** Each backend is asked
    for a fixed pool (`_MIN_CANDIDATES`, 50) regardless of the caller's `limit`,
    which then only truncates. Frozen from a live failure:
    `search_api("PipecatClientProvider", chunk_type="function")` dropped the
    definition (`client-react/src/PipecatClientProvider`) at `limit` ≤ 15 and
    ranked it first at `limit` ≥ 20, because exactly `limit` candidates let files
    that merely mention the name fill the pool. Run it at `limit` 5, 10, 20 and 50:
    the definition is present at every one, and each shorter result is a prefix
    of the `limit=50` result. Repeat with `search_api("send_dtmf")`. Regression:
    `tests/unit/test_retrieval.py::TestCandidatePool`.

53. **`repos` commands against a scratch config (PR 1).** Never point this at
    your real `config.toml`. Run
    `export PIPECAT_HUB_CONFIG_FILE="$(mktemp -d)/config.toml"` (`mktemp -d`
    already creates the directory 0700), then:
    `uv run pipecat-context-hub repos list` (effective list, every slug tagged
    `default`, and the consulted cwd line);
    `repos add pipecat-ai/tail` prints `Added pipecat-ai/tail` plus the
    `refresh` reminder, and `repos list` now shows it tagged `catalog`;
    repeat the add for `Already in config.toml`; `repos add not-listed/repo`
    exits 1 and says to pass `--unlisted`. Then
    `PIPECAT_HUB_EXTRA_REPOS=x/y uv run pipecat-context-hub repos add pipecat-ai/whisker`
    exits 1 naming layer `env`; with `--config-only` it succeeds and
    `repos list` names the shadowing layer, and the reminder says the add is not
    in effect there; the matching `--config-only` remove warns against
    `refresh --prune`. `repos list --groups` names the catalog groups. Finish with
    `repos remove pipecat-ai/tail` (`Removed`) and `repos remove --group <name>`.
    A `parseable = false` repo (for example `repos add pipecat-ai/pipecat-client-ios`)
    adds with a stderr warning, `repos add --group client-sdks` skips it
    (`Nothing to add`), and `repos remove --group client-sdks` removes it. A refusal
    of a slug that is already in the file names the scratch path
    (`PIPECAT_HUB_CONFIG_FILE`), and no `Loaded N key(s)` line appears on stderr.
    Confirm no network access happens (works offline) and that the scratch
    file keeps its comments. Unit-side counterpart: `tests/unit/test_cli_repos.py`; the real console script
    is driven by `tests/integration/test_repos_console_script.py` (POSIX-only).

54. **Configured text never reaches the terminal raw (PR 1).** From the repo
    root, `uv run pipecat-context-hub check-deprecation PipelineTask | python -m json.tool`
    still parses. Then build a throwaway project whose `.env` carries an ESC
    byte (`HOME` is pointed into it too, so the reset target is a scratch
    "home"):
    `hub="$PWD/.venv/bin/pipecat-context-hub"; d="$(mktemp -d)"; mkdir "$d/home" "$d/proj"; cd "$d/proj"`,
    `printf 'PIPECAT_HUB_DATA_DIR=../home/\033[2J/..\nPIPECAT_HUB_EXTRA_REPOS=a/b\033[2J\n' > .env`.
    Run `HOME="$d/home" "$hub" status 2>&1 | cat -v` (exit 2, the path shown
    escaped as `\x1b[2J`), `HOME="$d/home" "$hub" repos list 2>&1 | cat -v`
    (`'a/b\x1b[2J' [invalid]  [unlisted]`) and
    `HOME="$d/home" "$hub" refresh --reset-index 2>&1 | cat -v` (exit 1,
    `Refusing to delete '../home/\x1b[2J/..' [invalid]`). No output line may
    contain a raw `^[`. Unit-side counterpart: `tests/unit/test_terminal.py`.

55. **Corpus hint on unindexed vendors (2026-10-17).** The hint is deterministic
    (a catalog alias in the query text plus an unindexed repo), never confidence-
    gated. Against the live index, with `search-examples` and `search-docs` at
    `--limit 3` (the CLI and MCP door give identical JSON):
    - `AWS Bedrock Nova Sonic voice agent` -- `corpus_hint` present with
      `matched_groups: ["aws"]` even though confidence is 0.95; its
      `repos_not_indexed` lists only the AWS repos with no records.
    - `Tavus avatar` -- `corpus_hint` present (group `tavus`).
    - `Murf TTS` -- no `corpus_hint` key (the `murf` group is indexed).
    - `Supermemory memory` -- no `corpus_hint` key (the `supermemory` group is
      indexed).
    A hint's `add_command` is `pipecat-context-hub repos add --config-only --group
    <group>` (joined with `; ` for several groups). On the CLI the generic
    "results were poor or missing" stderr hint is suppressed when `corpus_hint` is
    present. After adding the group and running `refresh`, the same query carries
    no hint. Verdicts hold only while the live index matches the 2026-10-17
    provenance; a changed verdict is a data change, not a regression. Regression:
    `tests/unit/test_corpus_hint.py`.
56. **Corpus hint on identifier-shaped queries (issue #148).** An alias also
    matches the words of a CamelCase or snake_case identifier. With the
    vendor's catalog repos unindexed, `search-api` at `--limit 3` carries a
    `corpus_hint` for each of these (the CLI and MCP door give identical JSON):
    - `TavusVideoService` -- `matched_groups` includes `tavus`.
    - `AWSBedrockLLMService` -- includes `aws`.
    - `aws_bedrock` -- includes `aws`.
    - `GeminiLiveLLMService` -- includes `google`.
    - `get-code-snippet --symbol __init__ --class-name TavusVideoService` --
      includes `tavus` (`class_name` and `module` are scanned beside `symbol`;
      `search-api` scans its `--class-name` and `--module` filters too).
    Negatives, never a hint from any group: `LawsOfRobotics`, `FlawsInCode`,
    `claws_of_x`, `ClipSyncer`. With a group's repos indexed, its identifier
    query carries no hint. Item 55's verdicts are unchanged. Verdicts hold only
    while the live index matches the unindexed/indexed state of each group; a
    changed verdict is a data change, not a regression. Regression:
    `tests/unit/test_corpus_hint.py` (`test_issue_148_*`) and
    `tests/unit/test_cli_query.py` (`TestCorpusHintBothFrontDoors`).
57. **Bare deprecated member name returns a hint, not a clean `false`.**
    `uv run pipecat-context-hub check-deprecation trigger_user_turn_stopped` —
    `deprecated: false`, `status: null`, a `note`, exactly one candidate
    (`BaseUserTurnStopStrategy.trigger_user_turn_stopped`) with
    `replacement: "report_user_turn_stopped"`. Regression canary for a bare
    member name that previously read as `current`. Runnable:
    `scripts/smoke_check_deprecation.py` (HINT group, `HINT_EXPECTED`): it
    requires `deprecated: false`, `status: null`, `candidates_total == 1` and
    the expected symbol and replacement. Its CURRENT group requires
    `status == "current"` with explicit null `candidates` and `candidates_total`.
58. **Exact bare key keeps its verdict and lists siblings.**
    `uv run pipecat-context-hub check-deprecation InputParams` —
    `deprecated: true` (the exact registry key) plus `candidates` (other
    `*.InputParams` members, at most 10) and `candidates_total` above 10.
59. **A real method that shares a name with another class's deprecated member.**
    `uv run pipecat-context-hub check-deprecation FrameProcessor.setup` —
    `deprecated: false`, `status: null`, one candidate (`TaskManager.setup`; a
    second class registering a deprecated `setup` adds a second candidate, not a
    different verdict), and
    a `note` that says `setup` is registered only under another owner and that
    this does not make `FrameProcessor.setup` deprecated unless `FrameProcessor`
    inherits the member. Regression canary for a hint whose wording read as
    "possibly deprecated" for a current method.
60. **A dotted hint survives several owners, and parameter-style names stay `current`.**
    `uv run pipecat-context-hub check-deprecation Sub.trigger_disconnect` — a
    hint (`status: null`) with 5 candidates and a note that says "under other
    owners". `check-deprecation Sub.model` — `status: current`, no candidates
    (`model` has more owners than the 10-candidate cap). Regression canary for
    the hint disappearing once a second class registers the same member name.
61. **Settings recall for STT diarization (2026-11-19).** Dev plan
    `docs/dev_plans/20261117-fix-search-docs-cross-provider-recall.md`. A
    cross-provider settings query returns only some providers' Settings chunks at
    a small `--limit` while `.evidence.low_confidence` stays `false`; no ranking
    change fixes it, so the item checks the two workarounds and the instructions
    paragraph that points to them.
    - **Check** (`get_doc` does not use the reranker). First run
      `uv run pipecat-context-hub status`; it must exit 0 (exit 2 means the index
      is not ready, and the loop would then print twelve `FAIL` lines that are not
      a data change):
      ```
      for p in assemblyai aws deepgram elevenlabs meta nvidia openai smallest soniox speechmatics xai zoom-ai; do
        uv run pipecat-context-hub get-doc --path /api-reference/server/services/stt/$p.md --section Settings \
          | jq -e '.content | (split("\n")[0] == "## Settings") and ([split("\n")[] | select(startswith("## "))] | length == 1) and (split("\n") | any(test("^\\| `speaker_format` *\\|")))' >/dev/null \
          && echo "ok $p" || echo "FAIL $p"
      done
      ```
      Expected: `ok` for all twelve (verified live 2026-11-18). It covers the first
      Settings section only (the first line is `## Settings` and it is the only `## `
      heading, so a full-page fallback fails) and has a table row whose first cell is
      `speaker_format` (a row that only mentions it in a description does not count).
      It tests the content, not ranking.
    - **Note (dated; run it only after `status` exits 0, or an unready index prints
      an empty list that reads as a ranking change; needs the reranker on, `status`
      shows `reranker_enabled: true`)**: a hit qualifies when its chunk text
      (`get-doc --doc-id`) has a table row whose first cell is `speaker_format`. This prints the pages with a qualifying hit at `--limit 20`;
      expected twelve distinct `stt/<page>.md` URLs (last page at rank 19, a thin
      margin):
      ```
      uv run pipecat-context-hub search-docs "speaker diarization speaker_format" --limit 20 | jq -r '.hits[].doc_id' \
        | while read id; do uv run pipecat-context-hub get-doc --doc-id "$id" \
            | jq -r 'select(.content | split("\n") | any(test("^\\| `speaker_format` *\\|"))) | .source_url'; done | sort -u
      ```
      At `--limit 5` none qualifies and `.evidence.low_confidence` is still
      `false`; `get-doc` on a path without `.md`, or on a guessed filename such as
      `stt/smallest-ai.md` (the indexed page is `stt/smallest.md`), returns `Not Found`
      with exit 0, which is why the instructions say to take the path from a search hit.
      The path example in the tool metadata resolves: `get-doc --path
      /api-reference/server/frames/system-frames.md` returns the System Frames page.
      `--section Settings` returns the first Settings section only (the Deepgram page
      has four). The `area` examples in the `search_docs` metadata match pages, an
      area matches whole path segments, and a guessed area returns none (`--area guides`):
      ```
      uv run pipecat-context-hub search-docs "frame processor pipeline task" --area api-reference/server/services --limit 5 \
        | jq -e '(.hits | length > 0) and all(.hits[].citation.path; startswith("/api-reference/server/services"))'
      uv run pipecat-context-hub search-docs "frame processor pipeline task" --area api-reference --limit 5 \
        | jq -e 'any(.hits[].citation.path; startswith("/api-reference/server/services") | not)'
      uv run pipecat-context-hub search-docs "pipecat learn" --area pipecat --limit 20 \
        | jq -e '(.hits | length > 0) and all(.hits[].citation.path; startswith("/pipecat/"))'
      ```
      All three exit 0; the last fails if `pipecat` also returns `/pipecat-cloud/...` pages. A
      change here is a data or ranking change to triage, not a failure of the Check.
      Known limit: `get-doc --path /` returns `Not Found` for the SDK reference
      homepages indexed at `/` (a prefix lookup capped at 200 rows, then an exact
      filter); use their `--doc-id`.
    - **Instructions.** `uv run pytest tests/integration/test_report_hint_e2e.py -q`
      passes: it starts `serve` and asserts the real `initialize` response contains
      `**Provider settings:**` and that every Corpus hint trust warning ends before
      character 4096 (item 50 is the existing instructions item). Optional
      installed-tool check, run by you: `uv tool install --force --reinstall .` (a
      same-version rebuild may otherwise be reused), reconnect with `/mcp`, confirm
      the paragraph, then reinstall the released tool and confirm
      `pipecat-context-hub --version`.
    - **Provenance and triage.** The docs corpus is the live docs site at refresh
      time, not the framework pin, so the Check is keyed on content: the twelve
      pages' Settings sections, as of `last_refresh_at` 2026-11-18 and
      `indexed_framework_version` 1.16.0 (context, not identity). If the Check
      fails, run the same commands on `main` against the same index. A failure on
      `main` too is a data change (the docs or the index moved): re-measure the
      twelve pages and update this item. A pass on `main` and a failure on the
      branch is a regression in the branch. No unit test pins the data Check and
      Note, because no code path changed. The Instructions check has the unit pin
      (`tests/unit/test_server.py::TestServerInstructions`) and the e2e test, and
      is left out of the main-versus-branch rule: it fails on `main` until this PR
      merges.
62. **A refused clone prints the private-repo hint (when `shared/repo_access.py`, a
    clone site, or `docs/configuration.md`'s "Private repos" section changes).**
    Clone a repo that does not exist, with no credentials, and pass the real error
    through the message builder (needs network; touches no index):

    ```bash
    d=$(mktemp -d) && GIT_TERMINAL_PROMPT=0 uv run python - "$d" <<'PY'
    import sys
    from git import Repo
    from pipecat_context_hub.shared.repo_access import clone_failure_message
    slug = "<you>/no-such-repo-xyz"
    try:
        Repo.clone_from(f"https://github.com/{slug}.git", sys.argv[1] + "/clone", no_checkout=True)
    except Exception as exc:
        print(clone_failure_message(slug, exc))
    PY
    rm -rf "$d"
    ```

    The output is the plain `Failed to clone/fetch <slug>: ...` line, then one
    indented paragraph that starts `<slug> could not be read` and names the GitHub
    account in the environment. A local failure (a clone target in a read-only
    directory) must print the plain line only, no paragraph. Verified 2026-11-24
    against github.com (`Repository not found`).

63. **HTTP transport, both protocol eras** (when `server/http_transport.py`,
    `server/search_limit.py`, `serve`, or the `mcp` version changes). Start the
    working tree with `uv run pipecat-context-hub serve --transport http --port
    8011`; it logs `Listening on http://127.0.0.1:8011/mcp` after the models load.
    Then, in another shell:
    ```bash
    url=http://127.0.0.1:8011/mcp
    h=(-H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream')
    # handshake-era call, no initialize needed
    curl -si "$url" "${h[@]}" -H 'MCP-Protocol-Version: 2025-11-25' \
      -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"search_docs","arguments":{"query":"TTS + STT"}}}'
    # 2026-07-28 call
    curl -si "$url" "${h[@]}" -H 'MCP-Protocol-Version: 2026-07-28' -H 'Mcp-Method: tools/list' \
      -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{},"io.modelcontextprotocol/clientInfo":{"name":"smoke","version":"1"}}}}'
    ```
    Both answer `200` with JSON and no `mcp-session-id` header. The first holds
    search hits, the second lists 8 tools.
64. **HTTP refusals.** With the server from item 63 (same shell variables), each
    command prints the status shown:
    ```bash
    s=(-s -o /dev/null -w '%{http_code}\n')
    curl "${s[@]}" "$url" "${h[@]}" -H 'Host: evil.example.com' -d '{}'       # 421
    curl "${s[@]}" "$url" "${h[@]}" -H 'Origin: http://evil.example.com' -d '{}'  # 403
    curl "${s[@]}" "$url" "${h[@]}" -H 'Host: localhost:abc' -d '{}'          # 421
    curl "${s[@]}" "$url" "${h[@]}" -H 'Origin: http://localhost:abc' -d '{}'  # 403
    curl "${s[@]}" "$url" -H 'MCP-Protocol-Version: 2026-07-28'               # 405
    head -c 5000000 /dev/zero | curl "${s[@]}" "$url" "${h[@]}" --data-binary @-  # 413
    curl "${s[@]}" "$url" "${h[@]}" -H 'Origin: http://localhost' -H 'Origin: http://evil.example.com' -d '{}'  # 403
    { printf 'X-Long: '; head -c 400000 /dev/zero | tr '\0' a; } | curl "${s[@]}" "$url" "${h[@]}" -H @- -d '{}'  # 400
    ```
65. **HTTP startup refusals.** Each exits 1 with a one-line reason:
    `uv run pipecat-context-hub serve --port 8011` (needs `--transport http`),
    `... serve --transport http --host 0.0.0.0` (needs `--allowed-host`), and,
    with the server from item 63 running, `... serve --transport http --port
    8011` (cannot listen, before any model loads).
66. **HTTP from a real client, and shutdown.** With the server from item 63, run
    `claude mcp add --transport http -s local hub-http http://127.0.0.1:8011/mcp`,
    ask the client to call `get_hub_status` and `search_api("DailyTransport")`
    through `hub-http`, and expect a non-empty index and hits. Remove it with
    `claude mcp remove hub-http -s local`. Then press Ctrl-C on the server: it
    logs `Shutdown: index closed.` and `echo $?` prints `0`.
67. **A match late in a long function.** Run
    `uv run pipecat-context-hub search-api "Sometimes the HTTP service can take more than 3 seconds without sending"`
    and expect `TTSService.append_to_audio_context` first, with
    `low_confidence` `false`. The text is a comment about 1,700 characters into
    that method's chunk. Until the reranker chose its window, it scored only the first
    1,000 characters. Rank before: 17, so not in the top 10, with `low_confidence` `true`.
    Rank after: 1, with `low_confidence` `false`. If upstream removed the comment, take another
    query from the JSON report of `just benchmark-rerank-window`, which is
    written only when `PIPECAT_HUB_RERANK_WINDOW_OUTPUT` names a file. Unit
    counterpart: `test_frozen_live_failure_smoke_item_67`.
68. **Query words in a window's label (when `rerank_window.py` changes).** A
    later window starts with a label, such as the function name or file path.
    Run each query and expect the target first, with `low_confidence` `false`:

    | Command | Expected first | When it was missing from the top 10 |
    |---|---|---|
    | `search-api "TTSService pending"` | `TTSService._handle_tts_speak` | the label did not count for later windows |
    | `search-examples "worker falling"` | `examples/multi-worker/sensor-controller/sensor.py` | the same |
    | `search-examples "transcription translation"` | `examples/transcription/transcription-gladia-translation.py` | words of the label were dropped from the query |

    The first two failed before e58aa05. The third failed only with a fix that
    was rejected, so check it when you change how the label counts. The ranks
    are for pipecat at 8ffe5512 (1.18.0); at 1.19.0 `TTSService.stop` comes before the
    first target, with either storage. If upstream changed a target, take another query
    whose words are in the target's label or past character 1,000, but not all
    in its first 1,000 characters. Unit counterpart:
    `test_frozen_live_queries_smoke_item_68`, with the text of all three chunks.
69. **Common words in a question (when `rerank_window.py` changes).** Run each
    query with `search-api` and expect the target first, with `low_confidence`
    `false`:

    | Query | Expected first | Rank while common words counted |
    |---|---|---|
    | `how does KrispVivaFilter filter work and what does it call` | `KrispVivaFilter.filter` | 10 |
    | `how does MiniMaxHttpTTSService run tts work and what does it call` | `MiniMaxHttpTTSService.run_tts` | 7 |

    The label of a later window repeats the class and method, so an "and" that
    the start lacks was enough to score an unrelated part. The ranks are for
    pipecat at 8ffe5512. Unit counterpart:
    `test_frozen_live_queries_smoke_item_69`, with the text of both chunks.
70. **Index in Postgres.** Against a scratch database with pgvector (setup in
    [configuration.md](configuration.md#keeping-the-index-in-postgres)), set
    `PIPECAT_HUB_DATABASE_URL` and run `refresh`, then `status` (non-zero counts, no
    password in the output) and `search-api "push_frame"`. Unset the variable and run
    the same search: with both indexes from the same commits, the top hits agree. Then, with
    the variable set again, start `serve --transport http --port 8011`, run `refresh --force`
    and keep calling `search_api`: no call fails or asks for a retry. With the server still
    running, `search_api` for `0` repeated 100 times, with spaces between, answers within
    a few seconds (its keyword half once ran for over a minute).

71. **Field names in docs pages.** After a `refresh --force`, run
    `uv run pipecat-context-hub get-doc --path /api-reference/server/frames/system-frames.md` and
    expect ``**timeout** `float` *required*`` under `UserIdleTimeoutUpdateFrame`. The page once had
    only "New idle timeout in seconds", without the name of the field. Then run it with
    `--path /api-reference/server/services/transport/daily.md` and expect
    ``**api_key** `str` (default: `""`)``: an empty default was once left out. With
    `--path /pipecat/learn/pipeline-termination.md`, expect two blank lines before
    `async def end_conversation`: one of them was once removed from the code. Unit-side
    counterparts: `test_a_field_keeps_its_name_type_and_default` and
    `test_the_index_has_code_as_it_is`.

72. **Version of framework source.** Run `uv run pipecat-context-hub search-api "PipelineWorker"
    --pipecat-version <version>` with the `indexed_framework_version` that `status` shows, and
    expect `version_compatibility` `"compatible"` for the hits from `pipecat-ai/pipecat`. This needs
    an index exactly at a release (`indexed_framework_commits_ahead` `0`, as with the default pin
    `latest`): past one, as after a `head` refresh, they are `"unknown"`. On the same index at a
    release, an older user version such as `0.0.95` gives `"unknown"`, also with
    `--compatible-only`: those hits are not left out. Every hit was once `"unknown"`. Unit-side
    counterparts: `test_records_name_the_pipecat_version`, and for a tag that is added to an indexed
    commit `test_every_record_names_the_release_that_status_shows`.

73. **Version of a file in a part of an example.** After a `refresh --force`, run
    `uv run pipecat-context-hub search-examples "PhoneLLM bot" --repo pipecat-ai/pipecat-examples
    --pipecat-version 1.18.0` and expect `"newer_required"` for `phonellm/server/bot.py`, while
    `phonellm/server/pyproject.toml` asks for `pipecat-ai>=1.19.0`. It was `"unknown"`, because only
    the files of `phonellm/` and above were read. Unit-side counterpart:
    `test_the_nearest_file_counts`.

74. **No line twice in a page.** After a `refresh --force`, run
    `uv run pipecat-context-hub get-doc --path /client/guides/building-a-voice-ui.md` and expect
    `const isConnected` three times, as in the page itself (2026-12-30), and once at most in each
    code block. Text that two chunks share was once shown twice. Unit-side counterparts:
    `test_a_page_has_no_line_twice`, `test_a_chunk_says_how_much_of_it_repeats_the_one_before`.

75. **The whole file of an example.** `search-examples "function calling"`, then `get-example`
    with the ID of a hit whose file is longer than its snippet, such as
    `examples/turn-management/turn-management-detect-user-waiting.py` (it once returned about
    ten lines, from the middle of a comment). `files[0].scope` is `full_file`, `content` starts
    with the first line of the file and equals it at the commit in `citation.commit_sha`, and
    `citation.line_range` lies inside it. Then take a hit in a file of more than 50,000
    characters: `scope` is `excerpt`, and `--line-start` with `line_end + 1` continues it
    without a gap until `line_end` equals `total_lines`. Run it with both storages when the index code changed.

76. **READMEs are stored once.** Before a `refresh` with new index code, note what `get-example`
    answers for some examples with a README, such as a hit of `search-examples "voice bot"`. After it,
    also for repos that the `refresh` skipped, `metadata.readme_content` and `readme_truncated` are
    the same. This command, which searches for what the conversion does, gives 0. Put
    the path of the data directory in place of `DATA_DIR`:

    ```bash
    sqlite3 "DATA_DIR/metadata.db" "SELECT count(*) FROM chunks
      WHERE metadata_json GLOB '*\"readme_content\": \"[^\"]*'"
    ```

    `SELECT count(*) FROM readmes` gives a number far below that of the chunks. With `--tag rag`,
    `search-examples` does not return chunks for a README that has "storage". Unit-side
    counterparts: `test_get_example_answers_as_frozen`,
    `test_a_tag_that_only_the_readme_names_is_not_found`.
77. **Examples with code only in subfolders.** After a `refresh --force`, run
    `uv run pipecat-context-hub search-examples "twilio inbound call" --repo pipecat-ai/pipecat-examples`
    and `search-examples "simple chatbot client and server" --repo pipecat-ai/pipecat-examples`.
    Expect hits under `twilio-chatbot/` and `simple-chatbot/`. Both folders were missing from the
    index, as were 24 others of the 41, because no code file sits directly in them.
    `twilio-chatbot/inbound` and `twilio-chatbot/outbound` are examples of their own, and
    `simple-chatbot` is one: `get-example` with the `example_id` of a hit in it gives a
    `metadata.key_files` with `simple-chatbot/server/` files. Then
    `search-examples "tracing" --repo pipecat-ai/pipecat-examples --execution-mode local` must
    find examples under `open-telemetry/`, and `p2p-webrtc/voice-agent/bot.py` must be indexed.
    Offline counterparts: `assert_no_example_dir_missed` in `tests/smoke/invariants.py` and
    `TestRootLevelLayouts` in `tests/unit/test_github_ingest.py`.
78. **Versioned builds (when `builds/`, `postgres_versions.py` or `cli_builds.py` change).**
    Against a scratch database, as in item 70, run `builds create --version 1.19`, then
    `builds create --version 1.18 --docs-commit 238861c6356aa26f90afc36f733edf6a191278a9`
    (about 20 minutes each). `builds show` lists 1.18 as `frozen by 1.19.0`. Running the second
    command again without `--docs-commit` says that 1.18 is up to date. With
    `PIPECAT_HUB_INDEX_VERSION=1.19`, `search-api "S3RecordingStorage"` finds
    `pipecat.audio.recording.s3`; with `1.18`, no hit names it, and `status` reports
    `indexed_framework_version` 1.18.0. `builds show 1.19 --lock > FILE`, then
    `builds create --lock FILE --force`: `record_digest` in `builds show 1.19 --report` stays the same.
    With an empty `HF_HOME`, `builds fetch-models` exits 0, and a search of 1.19 then works there.
    Unit-side counterpart: `tests/integration/test_builds_create.py`.

If any of these fail, investigate before merging — the unit test suite will
not catch the regression.

## CLI query smoke (when `cli_query.py` or tool dispatch changes)

The query subcommands share the MCP tool handlers, so the numbered checks
above cover retrieval; these confirm the CLI front door itself against the
live local index:

1. `uv run pipecat-context-hub check-deprecation PipelineTask` — valid JSON
   on stdout in under ~1s (no embedding-model load on lookup commands)
2. `uv run pipecat-context-hub status` — `total_records` non-zero,
   `last_refresh_at` recent, reranker fields populated
3. `uv run pipecat-context-hub search-api "WebsocketServerParams" --limit 3`
   — hits include `pipecat.transports.websocket.server` (models load; ~3s)
4. `uv run pipecat-context-hub get-doc` (no flags) — exit 1, one-line
   validation message on stderr, empty stdout
5. `PIPECAT_HUB_DATABASE_URL= PIPECAT_HUB_CONFIG_FILE= PIPECAT_HUB_DATA_DIR=$(mktemp -d) uv run pipecat-context-hub status` —
   exit 2 (`EXIT_INDEX_UNREADY`, `shared/exit_codes.py`), stderr says to
   run `refresh`, and (this is an empty-index first run, the most routine
   of the three exit-2 paths) also
   carries the "if this persists after trying that, file a bug report at
   .../issues/new?template=bug-report.yml" hint. E2e counterpart (real CLI
   subprocess against a genuinely empty on-disk index, no mocks):
   `tests/integration/test_report_hint_e2e.py::
   test_cli_empty_index_delivers_bug_report_hint_on_stderr`.
5a. **Refresh lock and refresh refusals** (when `shared/index_lock.py`, `cli.py`'s
   `refresh`, or the exit codes change). `refresh` holds an exclusive
   `<dirname>.refresh.lock` (a sibling of the data dir, so `--reset-index` cannot
   delete it); readers hold it shared only while opening. While a `refresh` is
   rewriting the index, `status` / `search-*` / `get-doc` / `check-deprecation`
   exit 75 (`EXIT_REFRESH_IN_PROGRESS`, retry in 60-120 s), and a second `refresh`
   that finds the lock busy also exits 75. `refresh` refuses to start with under
   5 GB free on the data-dir volume (exit 1; `PIPECAT_HUB_MIN_FREE_GB`, `0` disables).
   `refresh --force --reset-index` exits 1 if index files survive its delete.
   Unit counterparts: `tests/unit/test_index_lock.py`, `tests/unit/test_cli.py`,
   `tests/unit/test_cli_query.py`, `tests/unit/test_index_state_matrix.py`.
6a. **Pipecat CLI bridge** (when `plugin.py`, the command set, or `pyproject.toml`
   entry points change). Unit tests mount the bridge in-process; this confirms the
   real entry-point discovery path, which they cannot:
   ```bash
   uv tool install --reinstall "pipecat-ai[cli]" --with /path/to/pipecat-context-hub
   ```
   Note `--reinstall`: plain `--force` reuses a cached build of a local path and
   will silently test stale code. Then check parity with the direct CLI —
   `pipecat context-hub --help` lists every command, `pipecat context-hub refresh --help` shows
   `--force` (not an empty stub), `pipecat context-hub refresh --bogus` exits 2,
   `pipecat context-hub get-doc` exits 1, `pipecat context-hub status` exits 0 with **pure JSON on
   stdout** (agents pipe it), and `pipecat context-hub install --print-config` prints the
   config without changing anything.
7. `PIPECAT_HUB_STALE_AFTER_DAYS=1 uv run pipecat-context-hub search-docs "TTS"`
   — response JSON carries `index_staleness` with `age_days >= 1` and a `hint`
   (assuming the index is ≥1 day old); rerun without the env override on a fresh
   index and confirm `index_staleness` is **absent**. The footer must never
   appear on `status` / `get_hub_status` regardless of the threshold.
8. **Multi-concept CLI query with the reranker enabled** — run
   `uv run pipecat-context-hub search-docs "TTS + STT"` several times (say 5) with
   the reranker at its default (enabled). Every run must exit 0 with JSON on
   stdout. Frozen from a live failure: on the pre-ONNX backend this failed 12/12
   (10 SIGSEGV/SIGBUS, 2 hangs) because multi-concept fans out concurrent
   per-concept searches and the one-shot CLI has no pre-warm, so several threads
   raced to lazily construct the torch cross-encoder. `serve` pre-warms at boot
   and was unaffected, so only the CLI front door exposed it — run this from the
   CLI, not through MCP. Unit-side counterpart:
   `tests/integration/test_concurrent_model_load.py`.
9. **Reranker `not_cached` stderr warning** — run
   `PIPECAT_HUB_RERANKER_MODEL=cross-encoder/ms-marco-MiniLM-L-12-v2 uv run
   pipecat-context-hub search-docs "TTS"` (an allowlisted model that is
   typically not yet in the local HF cache; do **not** point `HF_HOME` at an
   empty directory instead — `services/embedding.py` resolves the embedding
   model from the same cache and `quiet_model_loading()` sets
   `HF_HUB_OFFLINE=1`, so an empty `HF_HOME` fails the command outright
   rather than reproducing this state). Confirm stdout is still valid JSON
   with no report-hint URL in it, and stderr carries a remediation-first
   warning naming `refresh` before
   `.../issues/new?template=bug-report.yml`. Unit-side counterpart:
   the `not_cached` parametrized tests in `tests/unit/test_cli_query.py`.
10. **Retrieval-quality stderr hint is command-aware** — run
    `uv run pipecat-context-hub get-code-snippet --symbol NonexistentSymbolXYZ123`
    (a symbol unlikely to resolve cleanly). Stdout stays valid JSON (an empty
    `snippets` list, or a non-empty one the handler itself flagged
    `low_confidence`) with no report-hint URL in it; stderr names
    `--symbol/--intent/--path` (never `--limit`, a flag `get-code-snippet`
    doesn't have) before
    `.../issues/new?template=retrieval-quality.yml`. Contrast with
    `uv run pipecat-context-hub search-docs "asdkjhaskjdhaksjdh nonsense query xyz123"`,
    whose hint does name `--limit`, since that command has one. Regression
    canary for a fix (`9b8508d`) where the hint's wording was a single fixed
    phrase naming a flag not every semantic command carries. Unit-side
    counterpart: `_SEMANTIC_META`'s AST enrollment guard
    (`test_semantic_meta_matches_needs_embeddings_call_sites`) and
    `TestRetrievalQualityHint` in `tests/unit/test_cli_query.py`.
