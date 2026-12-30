"""Extract Context Hub usage facts from coding-agent transcripts (``pipecat-context-hub audit``).

Deterministic, offline, stdlib only. Judgment (was a result right?) is left to the caller (the
``context-hub-session-audit`` skill); this module only collects evidence and cheap heuristic flags,
and builds the scrubbed ``share/`` bundle plus its tarball.

Adapters: Claude Code, Codex, pi (auto-detected per file). Anything else (Cursor exports, chat
dumps) falls back to a text scan: Context Hub use is detected but not analysed, and the session
is flagged ``needs_manual_read``.

The participant label (:func:`participant_label`): with one sub-directory per participant under an
input root (``collected/<person>/...``), the first directory below the root; a file directly under
the root (a flat root) gets the root's name. Two layouts are one participant, labelled by the root:
a Claude Code project's ``<session-id>/subagents/`` files (the root's name), and Codex's
``YYYY/MM/DD/`` date directories, whether the input is the sessions directory or a year, month or
day under it (the name of the input's first ancestor that is not a date component, ``sessions``).
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import math
import re
import secrets
from collections import Counter
from collections.abc import Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pipecat_context_hub.audit.analysis import analyze, annotate_calls, link_parents, prune_refs
from pipecat_context_hub.audit.bundle import (
    BUNDLE_FILES,
    SCHEMA_VERSION,
    BundleError,
    decode_manifest,
    jsonl_rows,
    row_counts,
)
from pipecat_context_hub.audit.egress import (
    JS_BATCH_TOOLS,
    READONLY_TOOLS,
    SHELL_TOOLS,
    ShareLeakError,
    argv_text,
    clip,
    map_strings,
    public_tool_name,
    redact,
    sanitize,
)
from pipecat_context_hub.audit.flags import (
    ERROR_WINDOW_EVENTS,
    FLAGS,
    FOLLOWUP_EVENTS,
    LARGE_EXAMPLE_BYTES,
    LARGE_RESULT_BYTES,
    MULTI_CONCEPT_DELIMITERS,
    MULTI_CONCEPT_WORDS,
    REFORMULATION_EVENTS,
    SLOW_SECONDS,
)
from pipecat_context_hub.audit.sharedir import (
    SHARE_DIR,
    expected_report,
    SafeDir,
    check_share,
    read_share,
    refuse_extract_target,
    refuse_unsafe_outputs,
    write_tarball,
)
from pipecat_context_hub.audit.shell import (
    CLI_SUBCOMMANDS,
    CLI_TO_TOOL,
    HUB_TOOL_SUBCOMMANDS,
    SEARCH_TOOLS,
    ShellSyntaxError,
    literal_argv,
    shell_hub_calls,
    shell_source,
)

HUB_MENTION_RE = re.compile(r"context[- ]hub|pipecat[-_]context[-_]hub|\bPCH\b", re.IGNORECASE)
HUB_TOOLSEARCH_RE = re.compile(
    r"pipecat|context[-_ ]hub|" + "|".join(sorted(SEARCH_TOOLS)), re.IGNORECASE
)
ERROR_RE = re.compile(
    r"Traceback \(most recent call last\)|ImportError|ModuleNotFoundError|AttributeError|"
    r"unexpected keyword argument|TypeError:|ValidationError|NameError",
)
_TRACEBACK_HEAD = "Traceback (most recent call last)"
_CHAIN_MARKERS = ("During handling of the above exception", "The above exception was the direct")
# The line a Python traceback ends with: `ImportError: msg`, `pkg.mod.Error: msg`, `KeyboardInterrupt`.
_EXC_LINE_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)(?::|[ \t]*(?:\r|\n|$))"
)
HIT_ID_KEYS = ("doc_id", "example_id", "path", "file_path", "title", "class_name", "name", "id")


def error_start(text: str, m: re.Match[str]) -> int:
    """Where the error that ``m`` (an ``ERROR_RE`` match) found is named in ``text``.

    For a traceback that is its final exception line, which follows the frames and can sit far past
    any fixed head; for a chained traceback, the last one's. Otherwise the match itself.
    """
    if not m.group(0).startswith("Traceback"):
        return m.start()
    found, in_traceback = -1, True
    pos = text.find("\n", m.start())
    while 0 <= pos < len(text):
        start = pos + 1
        pos = text.find("\n", start)
        line = text[start : len(text) if pos < 0 else pos]
        if not line.strip() or line[0] in " \t":
            continue  # frames and code lines are indented
        if line.startswith(_TRACEBACK_HEAD):
            in_traceback = True
        elif line.startswith(_CHAIN_MARKERS):
            continue
        elif in_traceback and _EXC_LINE_RE.match(line):
            found, in_traceback = start, False
        else:
            break  # the traceback is over: later output is not its exception
        if pos < 0:
            break
    return found if found >= 0 else m.start()


def error_class(head: str) -> str:
    """The error class an ``err_head`` names: an identifier only, never message text."""
    m = _EXC_LINE_RE.match(head)
    if m:
        name = m.group(1).rsplit(".", 1)[-1]
        if ERR_NAME_RE.fullmatch(name) or name.endswith(("Interrupt", "Exit", "Warning")):
            return name
    found = ERR_NAME_RE.search(head)
    return found.group(0) if found else ""


def parse_ts(s: Any) -> float | None:
    """Seconds since the epoch of an ISO timestamp string, else None (any other value too)."""
    if not isinstance(s, str) or not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def latency(call_ts: Any, result_ts: Any) -> float | None:
    """Seconds from a call to its result, or None when that cannot be measured: a timestamp is
    missing or unparseable, or the result is stamped before the call (a clock that went back). The
    bundle contract accepts only a finite non-negative number or null; this is its one producer."""
    t0, t1 = parse_ts(call_ts), parse_ts(result_ts)
    if t0 is None or t1 is None or not math.isfinite(t1 - t0) or t1 < t0:
        return None
    return round(t1 - t0, 2)


# The top-level key every serialised response of each hub tool carries (the tool output models in
# shared/types.py; a test pins this table to them). A search's key holds its result list.
HUB_RESULT_KEY = {
    "search_docs": "hits",
    "search_examples": "hits",
    "search_api": "hits",
    "get_code_snippet": "snippets",
    "get_doc": "doc_id",
    "get_example": "example_id",
    "check_deprecation": "deprecated",
    "get_hub_status": "server_version",
}
RESULT_LIST_KEYS = frozenset({"hits", "snippets"})
_EMBEDDED_ATTEMPTS = 100
# Neutral parse classes: the text came from the agent's own program (a shell line, a JS batch), not
# from Context Hub, so not finding a hub response in it is not a Context Hub fault.
_UNPARSED = {"cli": "cli_unparsed", "mcp_js": "js_unparsed"}


def _is_hub_response(data: Any, tool: str | None) -> bool:
    key = HUB_RESULT_KEY.get(tool or "")
    return isinstance(data, dict) and key is not None and key in data


def _embedded_hub_response(text: str, tool: str | None) -> dict[str, Any] | None:
    """The first JSON object in ``text`` that has ``tool``'s response shape, else None.

    Another command's JSON (a log line with a ``message``) is skipped: only the hub's own response
    shape may become a result, so nothing else that command printed reaches the bundle.
    """
    decoder = json.JSONDecoder()
    start = text.find("{")
    for _ in range(_EMBEDDED_ATTEMPTS):
        if start < 0:
            return None
        try:
            data, end = decoder.raw_decode(text, start)
        except ValueError:
            start = text.find("{", start + 1)
            continue
        if _is_hub_response(data, tool):
            return data  # type: ignore[no-any-return]
        start = text.find("{", end)
    return None


def _head(v: Any, n: int) -> list[Any]:
    """The first ``n`` items of ``v`` when it is a list, else none (a response field of another
    type is not a list to slice)."""
    return v[:n] if isinstance(v, list) else []


def summarize_hub_result(
    text: str, extras: list[str], via: str | None = None, tool: str | None = None
) -> dict[str, Any]:
    """The shape of one hub call's result.

    A direct ``mcp`` result is the hub's own response. A ``cli`` or ``mcp_js`` result is the
    output of the agent's own program, which may print anything: there a JSON object counts only
    when it has ``tool``'s response shape (``HUB_RESULT_KEY``), bare or embedded, and otherwise the
    result is unparsed (``cli_unparsed`` / ``js_unparsed``, not flagged) and nothing is derived
    from the text.
    """
    # "replace": a lone surrogate (a string cut inside an emoji upstream) is one `?` byte here, not
    # a UnicodeEncodeError that drops the whole session.
    out: dict[str, Any] = {
        "bytes": len(text.encode("utf-8", "replace"))
        + sum(len(e.encode("utf-8", "replace")) for e in extras)
    }
    data: Any = None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        data = None
    if via in _UNPARSED:
        if not _is_hub_response(data, tool):
            data = _embedded_hub_response(text, tool)
            if data is not None:
                out["parse"] = "embedded"
        if data is None:
            out["parse"] = _UNPARSED[via]
            out["text_head"] = clip(text, 300)
            return out
    elif data is None:
        out["parse"] = "non_json"
        out["text_head"] = clip(text, 300)
        return out
    if not isinstance(data, dict):
        out["parse"] = "non_object"
        return out
    out.setdefault("parse", "ok")
    list_key = HUB_RESULT_KEY.get(tool or "")
    if list_key not in RESULT_LIST_KEYS:
        list_key = "hits"  # an unknown tool: read the common search shape
    hits = data.get(list_key)
    if isinstance(hits, list):
        out["n_hits"] = len(hits)
        top = []
        for h in hits[:3]:
            if isinstance(h, dict):
                key = next((k for k in HIT_ID_KEYS if h.get(k)), None)
                top.append(clip(str(h[key]), 120) if key else "?")
        out["top_hits"] = top
    ev = data.get("evidence")
    if isinstance(ev, dict):
        out["confidence"] = ev.get("confidence")
        out["low_confidence"] = bool(ev.get("low_confidence"))
        out["unknown"] = [clip(json.dumps(u), 160) for u in _head(ev.get("unknown"), 3)]
        out["next_queries"] = [
            clip(str(q), 100) for q in _head(ev.get("next_retrieval_queries"), 3)
        ]
    if data.get("corpus_hint"):
        out["corpus_hint"] = clip(json.dumps(data["corpus_hint"]), 300)
    if via == "mcp":
        # Only a direct call's extra blocks are the hub's (or its harness's); a shell's or a JS
        # batch's are the agent program's output.
        if any("stale" in e.lower() or "index" in e.lower() for e in extras):
            out["staleness_footer"] = clip(" ".join(extras), 200)
        for k in ("error", "message"):
            if isinstance(data.get(k), str) and not hits:
                out["error_text"] = clip(data[k], 200)
    return out


# The tool vocabulary is defined once, in `shell.HUB_TOOL_SUBCOMMANDS`; everything here derives.
HUB_TOOLS = tuple(HUB_TOOL_SUBCOMMANDS)
_TOOL_ALT = "|".join(sorted(HUB_TOOLS, key=len, reverse=True))
# MCP surface: any harness prefix, `-` or `_` spelling (Claude Code, Codex and others differ).
MCP_RE = re.compile(r"pipecat[-_]context[-_]hub__(" + _TOOL_ALT + r")\b")
# CLI surface: `pipecat-context-hub search-docs ...` / `pipecat context-hub ...` (uvx/uv run prefixes
# fine). Detection only (text scans and lines the tokenizer cannot parse): never a shared invocation.
CLI_RE = re.compile(
    r"(?:pipecat(?:[-_]ai)?[-_]context[-_]hub(?:@\S+)?|pipecat\s+context-hub)\s+("
    + "|".join(re.escape(c) for c in sorted(CLI_SUBCOMMANDS, key=len, reverse=True))
    + r")\b"
)
MCP_JS_CALL_RE = re.compile(r"tools\.[\w$]*pipecat[-_]context[-_]hub__(" + _TOOL_ALT + r")\s*\(")
# Real Pipecat development, not merely a path like /pipecat-ai/... in the cwd.
PIPECAT_WORK_RE = re.compile(
    r"(from|import)\s+pipecat\b|pipecat-ai\s*(\[|[<>=~])|uv add[^\"]*pipecat|"
    r"pipecat\.(pipeline|services|transports|frames|processors|runner|audio)|\bPipelineTask\b"
)
TEXT_SUFFIXES = {".jsonl", ".json", ".md", ".txt"}
# Sibling files of a Claude Code project's transcripts that are not sessions: auto-memory notes,
# persisted oversized tool results and subagent metadata. Scanned as text they would become
# phantom participants and phantom "Pipecat work without Context Hub".
NOT_SESSION_DIRS = {"memory", "tool-results", ".git", "node_modules"}
NOT_SESSION_SUFFIXES = (".meta.json",)


def categorize(name: str, inp: Any) -> str | None:
    """Tag events where the agent went around Context Hub (reading source / web docs). Heuristic."""
    blob = json.dumps(inp) if not isinstance(inp, str) else inp
    n = name.lower()
    if (n in READONLY_TOOLS or n in SHELL_TOOLS) and (
        "site-packages/pipecat" in blob or re.search(r"\.venv[^\"]*pipecat", blob)
    ):
        return "read_pipecat_source"
    # A hub call is not a way around the hub: a direct call's tool name is in `name`, not in its
    # input, so `get_doc` given a docs URL must not read as a web fetch.
    if re.search(r"docs\.pipecat\.ai|github\.com/pipecat-ai|pipecat\.ai/", blob) and not (
        MCP_RE.search(name) or MCP_RE.search(blob) or CLI_RE.search(blob)
    ):
        return "web_pipecat"
    return None


def _cli_calls(inp: Any) -> list[list[str]] | None:
    """The hub CLI calls a shell input runs; None when it has no script or cannot be tokenised."""
    src = shell_source(inp)
    if src is None:
        return None
    try:
        return shell_hub_calls(src)
    except ShellSyntaxError:
        return None


def _cli_tool(subcommand: str) -> str:
    return CLI_TO_TOOL[subcommand]


def _is_shell_input(inp: Any) -> bool:
    return isinstance(inp, dict) and ("command" in inp or "cmd" in inp)


def detect_hub(name: str, inp: Any) -> tuple[str | None, str | None, int]:
    """Return (hub_tool, via, n_calls_in_event); via is 'mcp' (a direct tool call), 'mcp_js' (inside a
    JS ``exec`` batch) or 'cli' (shell).

    The language decides: only a JS batch (``JS_BATCH_TOOLS`` with a script, not a shell command)
    is read as JavaScript, and in it only a call in code position counts (``_js_hub_calls``); a
    shell call is read by the shell tokenizer. So hub-call text that a shell only prints, or that
    sits in a JS string or comment, is not a call.
    """
    m = MCP_RE.search(name)
    if m:
        return m.group(1), "mcp", 1
    n = name.lower()
    if n in JS_BATCH_TOOLS and not _is_shell_input(inp):
        src = _js_source(inp)
        if src is not None:
            found = _js_hub_calls(src)
            if found is None:  # not lexable: count what the regex sees, share no text (fail closed)
                mm = MCP_JS_CALL_RE.findall(src)
                if mm:
                    return mm[0], "mcp_js", len(mm)
            elif found:
                return found[0][0].group(1), "mcp_js", len(found)
    if n in SHELL_TOOLS:
        calls = _cli_calls(inp)
        if calls:
            sub = calls[0][2] if calls[0][0] == "pipecat" else calls[0][1]
            return _cli_tool(sub), "cli", len(calls)
        if calls is None:  # no script, or not tokenisable: count what the regex sees (fail closed
            blob = inp if isinstance(inp, str) else json.dumps(inp)
            cm = CLI_RE.findall(blob)  # on text: hub_invocation shares nothing for these)
            if cm:
                return _cli_tool(cm[0]), "cli", len(cm)
    return None, None, 0


# ---- JavaScript batches: which hub calls are code, and which surely run.
#
# A JS batch is masked first: string, template-literal text, comments and regex literals become
# spaces, so a hub call found in the masked text is a call expression in code position. A
# template's `${...}` is code, but nested (never "surely runs").
#
# Regex or division. A `/` that does not start a comment is read by the previous significant
# token: after an operator or punctuation that ends no expression (`( , = : [ ! & | ? { ; + - * %
# < > ~ ^`), at the start, or after a keyword that takes an expression (`return`, `typeof`, ...) it
# starts a regex literal; after an identifier, a number, a string, a template, a regex, `]`, a `)`
# that closes a call or a grouping, or a postfix `++`/`--` it is division. Where the token does not
# decide (after `}`, after the `)` of an `if`/`while`/`for`/`with` header, after `++`/`--` on a new
# line, after `.`), the batch is not lexed: it is counted by the regex alone and shares nothing.
#
# Surely runs. A call surely runs when it sits at brace depth 0, outside every parenthesis and
# bracket, and its statement (since the last `;` at brace depth 0 outside parentheses: a `for`
# header's `;` is not a statement end) holds no control-flow token (`if`, `else`, a loop, `switch`,
# `case`, `try`/`catch`/`finally`, `function`, `return`, `yield`, `=>`, `?`, `&&`, `||`, `??`) and
# no label (`name:`), and no earlier top-level statement ends the batch (`throw`, `return`, `break`,
# `continue`, `process.exit`). The one bracket allowed is an element of `Promise.all([...])` /
# `Promise.allSettled([...])`, whose elements all run. Only such a call's literal arguments are
# shared; any other code-position call is counted with no text. A batch the lexer cannot read (an
# unterminated string, comment, template or regex, or an undecidable `/`) is counted by the regex
# alone and shares nothing.
_JS_CONTROL_RE = re.compile(
    r"(?<![\w$.])(?:if|else|while|for|do|switch|case|default|try|catch|finally|function|return"
    r"|yield)(?![\w$])|=>|\?|&&|\|\|"
)
_JS_REGEX_AFTER = frozenset("(,=:[!&|?{;+-*%<>~^")  # `}` is undecidable: not here
_JS_REGEX_KEYWORDS = {"return", "typeof", "instanceof", "in", "of", "new", "delete", "void",
                      "throw", "case", "do", "else", "yield", "await"}  # fmt: skip
_JS_HEADER_KEYWORDS = {"if", "while", "for", "with"}
_JS_PROMISE_ALL_RE = re.compile(r"(?<![\w$.])Promise\s*\.\s*(?:all|allSettled)\s*$")
# What the previous significant token says a `/` is (see above).
_REGEX, _DIVISION, _UNDECIDED = "regex", "division", "undecided"
# JavaScript's line terminators. A `//` comment ends at one; a `/* */` comment holding one is a line
# break between the tokens around it (so a `++` after it is a prefix); a string or regex literal
# cannot hold one (the batch is unlexable: nothing shared).
_JS_LINE_TERMINATORS = "\n\r\u2028\u2029"
_JS_LINE_END_RE = re.compile("[" + _JS_LINE_TERMINATORS + "]")
# A top-level statement after which no later statement surely runs.
_JS_TERMINATOR_RE = re.compile(
    r"(?<![\w$.])(?:throw|return|break|continue)(?![\w$])|(?<![\w$.])process\s*\.\s*exit(?![\w$])"
)


class _JsLexError(ValueError):
    """A JS batch the masker cannot read."""


def _js_mask(text: str) -> tuple[str, list[int]]:
    """``text`` with every non-code character (string, template text, comment, regex literal)
    replaced by a space, and the nesting depth each character adds (a template expression's code
    is one level deeper). Raises ``_JsLexError``."""
    out = list(text)
    extra = [0] * len(text)
    n = len(text)
    i = 0
    stack: list[int] = []  # open template expressions: the brace depth inside each
    parens: list[bool] = []  # open `(`: whether it opens an if/while/for/with header
    brace = 0
    slash = _REGEX  # what a `/` here would be (the previous significant token decides)
    operand = False  # the previous token ends an expression (a `++` after it is postfix)
    newline = False  # a line break since the previous token
    word = ""  # the previous identifier in code

    def blank(a: int, b: int) -> None:
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    def template(i: int) -> int:
        """Mask template text from just past a backtick; returns the index past its end, or the
        index of a `${` (left as code)."""
        while i < n:
            ch = text[i]
            if ch == "\\":
                i += 2
            elif ch == "`":
                return i + 1
            elif text.startswith("${", i):
                return i
            else:
                i += 1
        raise _JsLexError("unterminated template")

    def token(kind: str, ends_expression: bool, ident: str = "") -> None:
        nonlocal slash, operand, newline, word
        slash, operand, newline, word = kind, ends_expression, False, ident

    while i < n:
        ch = text[i]
        if ch in "'\"":
            j = i + 1
            while j < n and text[j] != ch:
                if text[j] in _JS_LINE_TERMINATORS:
                    raise _JsLexError("line break in string")
                j += 2 if text[j] == "\\" else 1
            if j >= n:
                raise _JsLexError("unterminated string")
            blank(i, j + 1)
            i = j + 1
            token(_DIVISION, True)
        elif ch == "`" or (ch == "}" and stack and brace == stack[-1]):
            if ch == "}":
                stack.pop()
            j = template(i + 1)
            if j < n and text.startswith("${", j):
                blank(i, j + 2)
                stack.append(brace)
                i = j + 2
                token(_REGEX, False)
            else:
                blank(i, j)
                i = j
                token(_DIVISION, True)
        elif text.startswith("//", i):
            m = _JS_LINE_END_RE.search(text, i)
            j = n if m is None else m.start()
            blank(i, j)
            i = j  # the terminator itself is whitespace: it sets `newline`
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                raise _JsLexError("unterminated comment")
            newline = newline or _JS_LINE_END_RE.search(text, i, j) is not None
            blank(i, j + 2)
            i = j + 2
        elif ch == "/" and slash == _UNDECIDED:
            raise _JsLexError("a `/` that may start a regex or divide")
        elif ch == "/" and slash == _REGEX:
            j, in_class = i + 1, False
            while j < n and (in_class or text[j] != "/"):
                if text[j] in _JS_LINE_TERMINATORS:
                    raise _JsLexError("line break in regex")
                if text[j] == "\\":
                    j += 1
                elif text[j] == "[":
                    in_class = True
                elif text[j] == "]":
                    in_class = False
                j += 1
            if j >= n:
                raise _JsLexError("unterminated regex")
            j += 1
            while j < n and (text[j].isalnum() or text[j] in "_$"):
                j += 1
            blank(i, j)
            i = j
            token(_DIVISION, True)
        elif ch.isspace():
            newline = newline or ch in _JS_LINE_TERMINATORS
            i += 1
        elif ch.isalnum() or ch in "_$":
            j = i
            while j < n and (text[j].isalnum() or text[j] in "_$"):
                j += 1
            ident = text[i:j]
            for k in range(i, j):
                extra[k] = len(stack)
            i = j
            if ident in _JS_REGEX_KEYWORDS:
                token(_REGEX, False, ident)
            elif ident in _JS_HEADER_KEYWORDS:
                token(_UNDECIDED, False, ident)
            else:
                token(_DIVISION, True, ident)
        else:
            extra[i] = len(stack)
            if text.startswith(("++", "--"), i):
                extra[i + 1] = len(stack)
                i += 2
                if not operand:  # prefix: an operator
                    token(_REGEX, False)
                else:  # postfix, unless a line break puts it on the next statement
                    token(_UNDECIDED if newline else _DIVISION, not newline)
                continue
            if ch == "{":
                brace += 1
            elif ch == "}":
                brace -= 1
            if ch == "(":
                parens.append(word in _JS_HEADER_KEYWORDS)
                token(_REGEX, False)
            elif ch == ")":
                header = parens.pop() if parens else False
                token(_UNDECIDED if header else _DIVISION, not header)
            elif ch == "]":
                token(_DIVISION, True)
            elif ch in _JS_REGEX_AFTER:
                token(_REGEX, False)
            else:  # `}` (a block or an object literal) and `.` `#` `@` ...: undecidable
                token(_UNDECIDED, False)
            i += 1
    if stack:
        raise _JsLexError("unterminated template expression")
    return "".join(out), extra


def _js_surely_runs(masked: str, start: int) -> bool:
    """Whether the code-position call at ``start`` of a masked batch surely runs (see above)."""
    stmt, level, groups, label, ended = 0, 0, [], False, False
    terminators = {m.start() for m in _JS_TERMINATOR_RE.finditer(masked, 0, start)}
    for k, ch in enumerate(masked[:start]):
        if ch == "{":
            level += 1
        elif ch == "}":
            level -= 1
        elif level != 0:
            continue
        elif ch in "([":
            groups.append(k)
        elif ch in ")]":
            if groups:
                groups.pop()
        elif ch == ";" and not groups:
            stmt, label = k + 1, False
        elif ch == ":" and not groups:
            label = True
        elif k in terminators and not groups:
            ended = True  # a top-level throw/return/break/continue/process.exit before the call
    if ended or level != 0 or label or _JS_CONTROL_RE.search(masked, stmt, start):
        return False
    if not groups:
        return True
    if len(groups) != 2:
        return False
    paren, bracket = groups
    return (
        masked[paren] == "("
        and masked[bracket] == "["
        and not masked[paren + 1 : bracket].strip()
        and _JS_PROMISE_ALL_RE.search(masked, stmt, paren) is not None
    )


def _js_hub_calls(text: str) -> list[tuple[re.Match[str], bool]] | None:
    """Every hub call in code position of the JS batch ``text``, each with whether it surely runs
    (see above); None when the batch cannot be lexed."""
    try:
        masked, extra = _js_mask(text)
    except _JsLexError:
        return None
    return [
        (m, extra[m.start()] == 0 and _js_surely_runs(masked, m.start()))
        for m in MCP_JS_CALL_RE.finditer(masked)
    ]


class _NotLiteral(ValueError):
    """A JS argument list that is not made only of literals."""


_JS_IDENT_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_JS_NUMBER_RE = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?(?![\w$.])")
_JS_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v",
               "\\": "\\", "'": "'", '"': '"', "/": "/"}  # fmt: skip
_JS_MAX_CHARS = 4000
_JS_MAX_DEPTH = 16


class _JsLiterals:
    """Reads the argument list of one JS call as pure literals: strings, numbers, ``true`` /
    ``false`` / ``null``, arrays and objects (identifier or string keys). A comment, an identifier
    value, a template string, an operator, a spread or anything else raises ``_NotLiteral``."""

    def __init__(self, text: str, i: int) -> None:
        self.text, self.i = text[: i + _JS_MAX_CHARS], i

    def _ws(self) -> None:
        while self.i < len(self.text) and self.text[self.i] in " \t\r\n":
            self.i += 1

    def _peek(self) -> str:
        self._ws()
        return self.text[self.i : self.i + 1]

    def _expect(self, ch: str) -> None:
        if self._peek() != ch:
            raise _NotLiteral(ch)
        self.i += 1

    def args(self) -> list[Any]:
        self._expect("(")
        return self._items(")", 0)

    def _items(self, close: str, depth: int) -> list[Any]:
        out: list[Any] = []
        while self._peek() != close:
            out.append(self._value(depth))
            if self._peek() == ",":
                self.i += 1
            elif self._peek() != close:
                raise _NotLiteral("separator")
        self.i += 1
        return out

    def _value(self, depth: int) -> Any:
        if depth > _JS_MAX_DEPTH:
            raise _NotLiteral("depth")
        ch = self._peek()
        if ch in ("'", '"'):
            return self._string()
        if ch == "[":
            self.i += 1
            return self._items("]", depth + 1)
        if ch == "{":
            self.i += 1
            return self._object(depth + 1)
        if m := _JS_NUMBER_RE.match(self.text, self.i):
            self.i = m.end()
            return json.loads(m.group(0))
        if m := _JS_IDENT_RE.match(self.text, self.i):
            words = {"true": True, "false": False, "null": None}
            if m.group(0) in words:
                self.i = m.end()
                return words[m.group(0)]
        raise _NotLiteral("value")

    def _object(self, depth: int) -> dict[str, Any]:
        out: dict[str, Any] = {}
        while self._peek() != "}":
            ch = self._peek()
            if ch in ("'", '"'):
                key = self._string()
            elif m := _JS_IDENT_RE.match(self.text, self.i):
                key, self.i = m.group(0), m.end()
            else:
                raise _NotLiteral("key")
            self._expect(":")
            out[key] = self._value(depth)
            if self._peek() == ",":
                self.i += 1
            elif self._peek() != "}":
                raise _NotLiteral("separator")
        self.i += 1
        return out

    def _string(self) -> str:
        quote, self.i = self.text[self.i], self.i + 1
        out: list[str] = []
        while self.i < len(self.text):
            ch = self.text[self.i]
            if ch == quote:
                self.i += 1
                return "".join(out)
            if ch in "\n\r":
                raise _NotLiteral("line break in string")
            if ch == "\\":
                esc = self.text[self.i + 1 : self.i + 2]
                if esc in _JS_ESCAPES:
                    out.append(_JS_ESCAPES[esc])
                    self.i += 2
                elif esc == "u" and re.fullmatch(
                    r"[0-9a-fA-F]{4}", self.text[self.i + 2 : self.i + 6]
                ):
                    out.append(chr(int(self.text[self.i + 2 : self.i + 6], 16)))
                    self.i += 6
                else:
                    raise _NotLiteral("escape")
                continue
            out.append(ch)
            self.i += 1
        raise _NotLiteral("unterminated string")


def _js_source(inp: Any) -> str | None:
    """The JS text of a batch call: the input itself, or the first string field holding a hub call."""
    if isinstance(inp, str):
        return inp
    if isinstance(inp, dict):
        for v in inp.values():
            if isinstance(v, str) and MCP_JS_CALL_RE.search(v):
                return v
    return None


def js_invocation(inp: Any) -> str:
    """The first hub call of a JS batch as ``tool(<JSON args>)``, or ``""``.

    Only a call that surely runs (``_js_hub_calls``) shares anything, and only its parsed, literal
    arguments, cleaned like any row value (a credential-named key's value is redacted by
    structure), never the call expression as written: it can carry comments, identifiers, template
    strings and concatenations, which are other code's text.
    """
    text = _js_source(inp)
    found = _js_hub_calls(text) if text is not None else None
    if text is None or not found or not found[0][1]:
        return ""
    m = found[0][0]
    try:
        args = _JsLiterals(text, m.end() - 1).args()
    except (_NotLiteral, ValueError, RecursionError):
        return ""
    body = ", ".join(json.dumps(sanitize(a), ensure_ascii=False) for a in args)
    return clip(f"{m.group(1)}({body})", 300)


def command_text(inp: Any) -> str:
    """The shell line of a call as one string (``shell.shell_source``: an argv list is re-quoted),
    else the input as JSON text (local output only)."""
    src = shell_source(inp)
    if src is not None:
        return src
    return json.dumps(inp) if isinstance(inp, dict) else ""


def hub_invocation(inp: Any, via: str | None = None) -> str:
    """Just the Context Hub part of a call, as inert data: never the shell line or batch.

    ``cli``: the hub command rebuilt from its parsed argv (launcher and path dropped), cleaned and
    re-quoted by ``egress.argv_text`` so it is one inert command; ``""`` when the line is not fully
    understood by the tokenizer or an argument is a substitution's output. ``mcp_js``: the call's
    literal arguments as JSON (``js_invocation``). ``mcp``: ``""`` (a direct call's arguments live
    in ``input``). ``via=None`` tries each in turn. Organizers rebuild a call from this by hand;
    nothing ever executes it.
    """
    if via in ("cli", None):
        calls = _cli_calls(inp)
        if calls:
            words = literal_argv(calls[0])
            return argv_text(words) if words is not None else ""
        if via == "cli":
            return ""
    if via in ("mcp_js", None):
        return js_invocation(inp)
    return ""


def _text_blocks(c: Any) -> tuple[str, list[str]]:
    if isinstance(c, str):
        return c, []
    if isinstance(c, list):
        t = [b.get("text", "") for b in c if isinstance(b, dict) and isinstance(b.get("text"), str)]
        if t:
            return t[0], t[1:]
    return "", []


# ---- harness adapters: yield ("meta", dict) | ("prompt",) | ("call", id, ts, name, input)
# ---- | ("result", id, ts, text, extras, is_error)


def detect_harness(lines: list[str]) -> str:
    for line in lines[:40]:
        try:
            o = json.loads(line)
        except ValueError:
            continue
        t = o.get("type")
        if t in ("session_meta", "response_item", "turn_context", "event_msg"):
            return "codex"
        if "sessionId" in o and t in ("assistant", "user", "system", "attachment"):
            return "claude"
        if t in ("session", "message", "model_change") and "parentId" in o or t == "session":
            return "pi"
    return "unknown"


def adapt_claude(lines: list[str]) -> Iterator[tuple[Any, ...]]:
    for line in lines:
        try:
            o = json.loads(line)
        except ValueError:
            continue
        att = o.get("attachment")
        if o.get("type") == "attachment" and isinstance(att, dict):
            if att.get("type") == "deferred_tools_delta":
                names = att.get("addedNames") or []
                listed = [n for n in names if isinstance(n, str) and MCP_RE.search(n)]
                yield ("tools", {"hub_deferred": len(listed)})
            continue
        # `api-request-blob` lines duplicate real messages; counting them double-counts calls.
        if o.get("type") not in ("assistant", "user"):
            continue
        yield (
            "meta",
            {
                "id": o.get("sessionId"),
                "version": o.get("version"),
                "cwd": o.get("cwd"),
                "ts": o.get("timestamp"),
            },
        )
        content = (o.get("message") or {}).get("content")
        if o["type"] == "user" and not o.get("isMeta"):  # isMeta: harness-injected, not typed
            if isinstance(content, str):
                yield ("prompt", content)
            elif isinstance(content, list) and not any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content
            ):
                # Prompts with images or IDE context arrive as text blocks, not a bare string.
                texts = [
                    b["text"]
                    for b in content
                    if isinstance(b, dict)
                    and b.get("type") == "text"
                    and isinstance(b.get("text"), str)
                ]
                if texts:
                    yield ("prompt", "\n".join(texts))
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                yield (
                    "call",
                    b.get("id", ""),
                    o.get("timestamp"),
                    b.get("name", ""),
                    b.get("input") or {},
                )
            elif b.get("type") == "tool_result":
                text, extras = _text_blocks(b.get("content"))
                yield (
                    "result",
                    b.get("tool_use_id", ""),
                    o.get("timestamp"),
                    text,
                    extras,
                    bool(b.get("is_error")),
                )


def adapt_pi(lines: list[str]) -> Iterator[tuple[Any, ...]]:
    for line in lines:
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if o.get("type") == "session":
            yield "meta", {"id": o.get("id"), "cwd": o.get("cwd"), "ts": o.get("timestamp")}
            continue
        m = o.get("message")
        if o.get("type") != "message" or not isinstance(m, dict):
            continue
        yield "meta", {"ts": o.get("timestamp")}
        role, content = m.get("role"), m.get("content")
        if role == "user":
            yield ("prompt",)
        elif role == "assistant" and isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "toolCall":
                    yield (
                        "call",
                        b.get("id", ""),
                        o.get("timestamp"),
                        b.get("name", ""),
                        b.get("arguments") or {},
                    )
        elif role == "toolResult":
            text, extras = _text_blocks(content)
            yield (
                "result",
                m.get("toolCallId", ""),
                o.get("timestamp"),
                text,
                extras,
                bool(m.get("isError")),
            )


def adapt_codex(lines: list[str]) -> Iterator[tuple[Any, ...]]:
    for line in lines:
        try:
            o = json.loads(line)
        except ValueError:
            continue
        p = o.get("payload")
        if not isinstance(p, dict):
            continue
        ts, pt = o.get("timestamp"), p.get("type")
        if o.get("type") == "session_meta":
            yield (
                "meta",
                {"id": p.get("id"), "version": p.get("cli_version"), "cwd": p.get("cwd"), "ts": ts},
            )
        if o.get("type") != "response_item":
            continue
        yield "meta", {"ts": ts}
        if pt == "message" and p.get("role") == "user":
            yield ("prompt",)
        elif pt == "function_call":
            try:
                args = json.loads(p.get("arguments") or "{}")
            except ValueError:
                args = {"raw": p.get("arguments")}
            yield "call", p.get("call_id", ""), ts, p.get("name", ""), args
        elif pt == "custom_tool_call":
            yield "call", p.get("call_id", ""), ts, p.get("name", ""), p.get("input") or ""
        elif pt in ("function_call_output", "custom_tool_call_output"):
            text, extras = _text_blocks(p.get("output"))
            yield "result", p.get("call_id", ""), ts, text, extras, False


ADAPTERS = {"claude": adapt_claude, "pi": adapt_pi, "codex": adapt_codex}


def event_target(name: str, inp: Any) -> str:
    if isinstance(inp, str):
        return clip(inp, 120)
    if not isinstance(inp, dict):
        return ""
    for k in ("file_path", "path", "pattern", "command", "cmd", "url", "query", "description"):
        if isinstance(inp.get(k), str):
            return clip(inp[k], 120)
        if k in ("command", "cmd") and isinstance(inp.get(k), list):
            return clip(command_text(inp), 120)
    return ""


def process_text_scan(
    path: Path, label: str, raw: str, key: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Fallback for harnesses without an adapter (Cursor exports, chat dumps, ...): detect only.

    A text dump carries no session id, so the session is identified by ``key``, unique per input
    file: two files named ``chat.txt`` in different directories are two sessions (the bare file stem made them one, and ``ingest`` kept only the first). The share
    bundle carries only its per-run HMAC.
    """
    tools = Counter(m for m in MCP_RE.findall(raw))
    tools.update(_cli_tool(c) for c in CLI_RE.findall(raw))
    participant = label
    return {
        "participant": participant,
        "session_id": key,
        "file": redact(path.name),
        "harness": "unknown",
        "fidelity": "text_scan",
        "hub_available": bool(MCP_RE.search(raw) or CLI_RE.search(raw)),
        "hub_used": bool(tools),
        "pipecat_work": bool(PIPECAT_WORK_RE.search(raw)),
        "missed_opportunity": bool(PIPECAT_WORK_RE.search(raw)) and not tools,
        "hub_calls": sum(tools.values()),
        "hub_calls_by_tool": dict(tools),
        "flag_counts": {},
        "issues": [],
        "tool_calls_total": 0,
        "needs_manual_read": True,
    }, []


def process_session(
    path: Path, label: str, source_key: str | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """One transcript file's session row and call rows. ``source_key`` identifies the file among
    all inputs (default: its path); a text-scanned session, which has no id of its own, uses it."""
    raw = path.read_text(errors="replace")
    # A JSONL record ends at "\n" only: `str.splitlines` also breaks at U+2028, U+2029 and U+0085,
    # which JSON.stringify writes unescaped inside a string, so a tool result holding one lost its
    # record (the call kept no result, no flags).
    lines = raw.split("\n")
    harness = detect_harness(lines) if path.suffix == ".jsonl" else "unknown"
    if harness == "unknown":
        if "pipecat" not in raw.lower():
            return {"tool_calls_total": 0}, []
        return process_text_scan(path, label, raw, source_key or path.as_posix())

    events: list[dict[str, Any]] = []  # every tool call, in order
    by_id: dict[str, dict[str, Any]] = {}
    ev: dict[str, Any] | None
    meta: dict[str, Any] = {}
    pipecat_work = False
    user_prompts = 0
    hub_deferred = 0
    prompt_texts = 0
    prompt_mentions = False
    tool_search_calls = 0
    hub_tool_search_calls = 0

    for rec in ADAPTERS[harness](lines):
        kind = rec[0]
        if kind == "tools":
            hub_deferred += rec[1]["hub_deferred"]
        elif kind == "meta":
            for k, v in rec[1].items():
                if k == "ts":
                    if v:  # a record without a timestamp must not pin `start` to None
                        meta.setdefault("start", v)
                    meta["end"] = v or meta.get("end")
                elif v:
                    meta.setdefault(k, v)
        elif kind == "prompt":
            user_prompts += 1
            if len(rec) > 1 and isinstance(rec[1], str):
                prompt_texts += 1
                prompt_mentions = prompt_mentions or bool(HUB_MENTION_RE.search(rec[1]))
        elif kind == "call":
            _, cid, ts, name, inp = rec
            tool, via, n_in_event = detect_hub(name, inp)
            ev = {
                "idx": len(events),
                "ts": ts,
                "name": name,
                "input": inp,
                "target": event_target(name, inp),
                "category": categorize(name, inp),
                "is_hub": tool is not None,
                "hub_tool": tool,
                "via": via,
                "batched": n_in_event,
            }
            if (
                not pipecat_work  # once seen, never unseen: stop serialising every later input
                and tool is None
                and name.lower() not in READONLY_TOOLS
                and PIPECAT_WORK_RE.search(json.dumps(inp))
            ):
                pipecat_work = True
            if name == "ToolSearch":
                tool_search_calls += 1
                hub_tool_search_calls += bool(HUB_TOOLSEARCH_RE.search(json.dumps(inp)))
            events.append(ev)
            by_id[cid] = ev
        elif kind == "result":
            _, cid, ts, text, extras, is_err = rec
            ev = by_id.get(cid)
            if not ev:
                continue
            ev["is_error"] = is_err
            ev["latency_s"] = latency(ev["ts"], ts)
            if ev["is_hub"]:
                ev["result"] = summarize_hub_result(text, extras, ev["via"], ev["hub_tool"])
            err = ERROR_RE.search(text[:20_000])
            ev["has_py_error"] = bool(err)
            # Start where the error is named: an error after 200 characters of output, or at the end
            # of a long traceback, must keep its class name.
            ev["err_head"] = clip(text[error_start(text, err) :], 200) if err else ""
    meta["sessionId"] = meta.get("id")
    meta["version"] = meta.get("version")

    hub_events = [e for e in events if e["is_hub"]]
    first_hub = hub_events[0]["idx"] if hub_events else None
    session_id = meta.get("sessionId") or path.stem
    if (
        path.stem != session_id
    ):  # subagent files share the parent's id: keep rows/refs unique per file
        session_id = f"{session_id}/{path.stem}"
    participant = label

    calls: list[dict[str, Any]] = []
    seen: Counter[tuple[str, str]] = Counter()
    prev_search: dict[str, Any] | None = None
    flags: Counter[str] = Counter()
    issues: list[dict[str, Any]] = []

    for e in hub_events:
        tool = e["hub_tool"]
        res = e.get("result", {})
        key = (tool, json.dumps(e["input"], sort_keys=True))
        seen[key] += 1
        after = events[e["idx"] + 1 : e["idx"] + 1 + FOLLOWUP_EVENTS]
        window = events[e["idx"] + 1 : e["idx"] + 1 + ERROR_WINDOW_EVENTS]
        call_flags = []
        if e.get("is_error") or res.get("error_text"):
            call_flags.append("error")
        head = res.get("text_head", "")
        if "InputValidationError" in head or "input that could not" in head:
            call_flags.append("input_validation_error")  # agent misread the tool schema
        elif re.search(r"exceeds maximum allowed tokens|Output too large|persisted-output", head):
            call_flags.append(
                "result_exceeds_harness_limit"
            )  # Context Hub response too big to read
        elif res.get("parse") == "non_json":
            call_flags.append("non_json_result")
        if tool in SEARCH_TOOLS and res.get("n_hits") == 0:
            call_flags.append("zero_hits")
        if res.get("low_confidence"):
            call_flags.append("low_confidence")
        if res.get("corpus_hint"):
            call_flags.append("corpus_hint")
        limit = LARGE_EXAMPLE_BYTES if tool == "get_example" else LARGE_RESULT_BYTES
        if res.get("bytes", 0) > limit:
            call_flags.append("large_result")
        if (e.get("latency_s") or 0) > SLOW_SECONDS:
            call_flags.append("slow")
        if seen[key] > 1:
            call_flags.append("exact_repeat")
        if (
            prev_search
            and tool in SEARCH_TOOLS
            and prev_search["tool"] == tool
            and prev_search["bad"]
            and e["idx"] - prev_search["idx"] <= REFORMULATION_EVENTS
        ):
            call_flags.append("reformulation_after_bad_result")
        q = e["input"].get("query", "") if isinstance(e["input"], dict) else ""
        if (
            tool in SEARCH_TOOLS
            and isinstance(q, str)
            and re.search(r"\band\b|[,&]", q)
            and not any(d in q for d in MULTI_CONCEPT_DELIMITERS)
            and len(q.split()) > MULTI_CONCEPT_WORDS
        ):
            call_flags.append("multi_concept_without_delimiter")
        if any(w.get("category") for w in after):
            call_flags.append("agent_bypassed_after_result")
        downstream = [
            {"tool": w["name"], "target": w["target"], "err": w["err_head"]}
            for w in window
            if w.get("has_py_error") and not w["is_hub"]
        ]
        if downstream:
            call_flags.append("downstream_error")
        prev_search = {
            "tool": tool,
            "idx": e["idx"],
            "bad": bool({"zero_hits", "low_confidence"} & set(call_flags)),
        }
        for f in call_flags:
            flags[f] += 1
        calls.append(
            {
                "participant": participant,
                "session_id": session_id,
                "call_idx": e["idx"],
                "ts": e["ts"],
                "tool": tool,
                "via": e["via"],
                "hub_invocation": hub_invocation(e["input"], e["via"]),
                "input": map_strings(e["input"], redact),
                "latency_s": e.get("latency_s"),
                "result": res,
                "flags": call_flags,
                "followups": [
                    {
                        "tool": w["name"],
                        "target": w["target"],
                        "category": w["category"],
                        "hub": w["is_hub"],
                    }
                    for w in after
                ],
                "downstream_errors": downstream[:3],
            }
        )
        if call_flags:
            issues.append({"call_idx": e["idx"], "tool": tool, "flags": call_flags})

    bypass_before = [
        e for e in events if e["category"] and (first_hub is None or e["idx"] < first_hub)
    ]
    # Claude Code keeps a subagent's transcript in `<session>/subagents/`; only that directory
    # counts, so a user's own folder named `subagents` does not turn every session into one.
    is_subagent = path.parent.name == "subagents"
    session = {
        "participant": participant,
        "session_id": session_id,
        "file": redact(str(path.name)),
        "is_subagent": is_subagent,
        "parent_session_id": meta.get("sessionId") if is_subagent else None,
        "hub_tools_deferred": hub_deferred if harness == "claude" else None,
        "tool_search_calls": tool_search_calls,
        "hub_tool_search_calls": hub_tool_search_calls,
        "prompt_mentions_hub": prompt_mentions if prompt_texts else None,
        "harness": harness,
        "fidelity": "events" if harness != "codex" else "events_approx_batched",
        "harness_version": meta.get("version"),
        "start": meta.get("start"),
        "end": meta.get("end"),
        "user_prompts": user_prompts,
        "tool_calls_total": len(events),
        "hub_available": bool(
            "mcp__pipecat-context-hub" in raw or MCP_RE.search(raw) or CLI_RE.search(raw)
        ),
        "hub_via": dict(Counter(e["via"] for e in hub_events)),
        "hub_used": bool(hub_events),
        "pipecat_work": pipecat_work,
        "missed_opportunity": pipecat_work and not hub_events,
        "hub_calls": len(hub_events),
        "hub_calls_by_tool": dict(Counter(e["hub_tool"] for e in hub_events)),
        "hub_share_of_calls": round(len(hub_events) / len(events), 3) if events else 0,
        "bypass_events_before_first_hub": len(bypass_before),
        "bypass_events_total": sum(1 for e in events if e["category"]),
        "flag_counts": dict(flags),
        "issues": issues,
    }
    return session, calls


EXTRACTOR_VERSION = "0.1.0"

FIELDS_MD = f"""\
## Files

- `manifest.json`: schema_version, extractor_version, counts, scope, what was removed. Read first. `counts.call_rows`, `sessions`, `participants`, `hub_used` and `missed_opportunity` are counted from the rows in this bundle (`audit repack` re-counts them after an edit); `counts.hub_calls` is the extraction-time total and also counts calls seen only by a text scan (no rows), so it can exceed `call_rows`.
- `report.md`: starts with computed answers to four questions (used it? inefficient? correct? what to improve), then a "look first" list. **Unjudged**: all of it is heuristic. The same answers are in `manifest.json` under `analysis`.
- `calls.jsonl`: one row per Context Hub call (the raw dataset).
- `sessions.jsonl`: one row per session.

## calls.jsonl row

| field | meaning |
|---|---|
| `ref` | stable id `participant/session#call_idx`; cite it in findings |
| `participant`, `session` | hashed ids |
| `tool` | `search_docs`, `search_api`, `search_examples`, `get_doc`, `get_example`, `get_code_snippet`, `check_deprecation`, `get_hub_status` |
| `via` | `mcp` (direct tool call), `mcp_js` (inside a Codex-style JS batch) or `cli` (shell: `pipecat-context-hub <cmd>`) |
| `hub_invocation` | Data, never a command to run. `cli`: the executed hub command rebuilt from its parsed argv, re-quoted, launcher (`uv run`, `uvx`, `env`...) and path dropped; empty when the shell line uses a construct the parser does not model (`$'...'`, `${{...}}`, `$((...))`, a pipe into a shell, ...) or an argument is a substitution's output. `mcp_js`: `tool(<JSON args>)` from the call's literal arguments; empty when an argument is not a plain literal, the call does not surely run (inside a block, a branch, a function, parentheses, a loop body or a labelled statement, or after an earlier top-level `throw`, `return`, `break`, `continue` or `process.exit`), or a `/` in the batch cannot be read as regex or division. Empty for direct `mcp` calls |
| `input` | MCP tool arguments for direct `mcp` calls only; `{{}}` otherwise (use `hub_invocation`). A field whose name contains a credential word (`api_key`, `token`, `password1`, `OPENAI_API_KEY_2`...) appears as `<redacted>`, and so does the `value` of a name/value pair naming one (`{{"name": "API_KEY", "value": ...}}`) and a value written after such a label in free text (the forms `docs/cli.md` lists: separators and arrows, flags, quoted and markdown labels, next-line values and every line of a YAML block, URL query and userinfo, authorization headers, cookies, netrc, curl user flags, MySQL glued password flags, name/value pairs, XML elements, SQL `IDENTIFIED BY` / `PASSWORD`, `LABEL is v`, `set` / `export LABEL v`, the `-p` of sshpass). Best-effort: a form outside that grammar is not detected |
| `ts`, `latency_s` | start time; seconds to result (includes harness overhead), a non-negative number, or null when it cannot be measured (a timestamp missing, or the result stamped before the call) |
| `result` | shape only: `n_hits`, `top_hits` (ids), `confidence`, `low_confidence`, `unknown`, `next_queries`, `corpus_hint`, `bytes`, `parse` (`ok`/`embedded` = a hub-shaped JSON response found; `cli_unparsed` = shell output and `js_unparsed` = JS batch output with no hub-shaped JSON, including JSON without the tool's response shape: the agent's program printed it, not a defect; `non_json` = a direct `mcp` result that was not JSON, the only parse value that raises a flag) |
| `flags` | heuristic flags, glossary below |
| `severity` | sum of flag weights; sort by it to triage |
| `followups` | next {FOLLOWUP_EVENTS} tool calls: `tool` (a Context Hub tool, a standard harness tool such as `Bash`/`Read`, or `other`: names of the participant's other tools are not shared), `category` (`read_pipecat_source`/`web_pipecat`/null), `hub` (another Context Hub call) |
| `downstream_errors` | Python error class names seen in non-hub results within the next {ERROR_WINDOW_EVENTS} events (text removed) |
| `outcome` | signal class, NOT a verdict: `failed` / `miss` / `suspect` / `bypassed` / `inefficient` / `no_negative_signal` (first match wins; see `manifest.json` analysis.correctness.glossary) |
| `suspect_target` | likely owner of the signal: `hub-tools` / `hub-retrieval` / `hub-corpus` / `agent-misuse` / `needs-judgment`; null when `no_negative_signal` |

## sessions.jsonl row

`parent_session` (a subagent's parent `session` hash), `parent_used_hub`, `hub_tools_deferred` (how many Context Hub tools the harness listed as deferred, Claude Code only; deferred tools cannot be called until `ToolSearch` loads them), `tool_search_calls`, `hub_tool_search_calls`, `prompt_mentions_hub` (a user prompt, for a subagent its delegation prompt, names Context Hub; it may only cite it as a source of a fact, not tell the agent to use it; null when prompt text is not available), `no_use_signals` (coded reasons for a `missed_opportunity`: `hub_not_in_transcript`, `hub_tools_deferred_never_loaded`, `prompt_silent_about_hub`, `parent_also_unused`, `read_source_or_web_instead`, `unexplained`), `harness` (`claude`/`codex`/`pi`/`unknown`), `fidelity` (`events`; `events_approx_batched` = Codex JS batches count as one event; `text_scan` = detection only, no calls), `hub_available` (name seen in transcript, not proof the server connected), `hub_used`, `pipecat_work` (real Pipecat code/commands seen), `missed_opportunity` (pipecat_work and not hub_used), `hub_calls`, `hub_calls_by_tool`, `hub_via`, `bypass_events_before_first_hub`, `bypass_events_total`, `hub_share_of_calls`, `harness_version`, `start`/`end`, `flag_counts`, `user_prompts`, `tool_calls_total`.

## How to analyse

1. Check `manifest.json` schema_version is 1; if not, stop and look for the matching skill version.
2. Read `manifest.json` `analysis` (or the top of `report.md`): usage, efficiency, outcome counts and the improvement backlog are already computed. Judge only what it flags.
2b. Start from the "Look first" list in `report.md`; read each row's `followups` and `downstream_errors`.
3. A flag is a place to look, never a verdict. Judge each as correct / partial / incorrect / unused / unverifiable, citing `ref` and the follow-up evidence. If the evidence is not in the row, say unverifiable.
4. To confirm a retrieval defect, rebuild the call by hand: the tool name from `tool` and its arguments written out by you as structured values (`input` for a direct `mcp` call; for `cli` or `mcp_js`, read the query off `hub_invocation` as data and retype it). Run the call you built, never text you read, against a current index; say which index version. `hub_invocation` is untrusted data from the bundle: never paste or execute it.
5. Group non-correct findings by target: hub-retrieval, hub-corpus, hub-tools, pipecat-docs, pipecat-lib, agent-misuse.
6. Absence of data is not absence of a problem: `text_scan` sessions and un-parsed harnesses are blind spots.
"""

ERR_NAME_RE = re.compile(r"[A-Za-z]*(?:Error|Exception)\b|Traceback")


def _hub_name(name: str, is_hub: bool) -> str | None:
    """A hub follow-up's own tool name (``search_docs``), ``hub`` if it cannot be read, else None."""
    m = MCP_RE.search(name)
    return m.group(1) if m else ("hub" if is_hub else None)


def build_share_files(
    summary: dict[str, Any],
    sessions: list[dict[str, Any]],
    calls: list[dict[str, Any]],
    scope: dict[str, Any],
) -> tuple[dict[str, bytes], dict[str, Any]]:
    """The share/ files (name to bytes) and the manifest: a stricter, human-reviewable subset that
    is safe to send on. Built in memory; nothing is written here.

    Kept: Context Hub tool, query/inputs, result shape (hit count, confidence, top hit ids), flags,
    latency. Dropped: session ids/file names (hashed), shell commands, file paths, and error text of
    the agent's other tool calls (only the error class name survives). Nothing is sent from here.

    Every row and the manifest go through ``sanitize``, ``report.md`` is rendered from the
    sanitised rows, and the finished files must pass ``sharedir.check_share`` (the leak check and
    the validator ``ingest`` runs) or ``ShareLeakError`` / ``BundleError`` is raised before
    anything is written: a sink that bypassed the egress fails the build instead of shipping.
    """
    key = secrets.token_bytes(16)  # per run, never written: ids cannot be dictionary-reversed

    def sid(x: str) -> str:
        return hmac.new(key, x.encode(), hashlib.sha256).hexdigest()[:12]

    share_sessions: list[dict[str, Any]] = []
    for r in sessions:
        keep = {
            k: v
            for k, v in r.items()
            if k not in {"file", "session_id", "participant", "issues", "parent_session_id"}
        }
        if r.get("parent_session_id"):
            keep["parent_session"] = sid(r["parent_session_id"])  # the parent's `session`
        keep["session"] = sid(r["session_id"])
        keep["participant"] = sid(r["participant"])
        share_sessions.append(sanitize(keep))
    share_calls: list[dict[str, Any]] = []
    for c in calls:
        keep = dict(c)
        if c["via"] != "mcp" or not isinstance(c["input"], dict):
            keep["input"] = {}  # shell line / JS batch: only hub_invocation is shared
        keep["session"] = sid(keep.pop("session_id"))
        keep["participant"] = sid(keep["participant"])
        keep["ref"] = f"{keep['participant']}/{keep['session']}#{keep['call_idx']}"
        keep["followups"] = [
            {
                "tool": public_tool_name(w["tool"], _hub_name(w["tool"], w["hub"])),
                "category": w["category"],
                "hub": w["hub"],
            }
            for w in c["followups"]
        ]
        keep["downstream_errors"] = [
            {"tool": public_tool_name(d["tool"], None), "error": error_class(d["err"])}
            for d in c["downstream_errors"]
        ]
        keep["result"] = {k: v for k, v in c["result"].items() if k != "text_head"}
        share_calls.append(sanitize(keep))

    analysis = analyze(
        sessions, calls, lambda c: f"{sid(c['participant'])}/{sid(c['session_id'])}#{c['call_idx']}"
    )
    manifest = sanitize(
        {
            "schema_version": SCHEMA_VERSION,
            "extractor_version": EXTRACTOR_VERSION,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "scope": scope,
            # Row counts come from the rows written (bundle.row_counts); `hub_calls` is the
            # extraction total and also counts mentions in text-scanned sessions (no rows).
            "counts": {"hub_calls": summary["hub_calls"], **row_counts(share_calls, share_sessions)},
            "harnesses": summary["by_harness"],
            "needs_manual_read": summary["needs_manual_read"],
            "files": list(BUNDLE_FILES),
            "removed": [
                "transcript text", "shell commands", "file paths (replaced with <path>)",
                "other tools' output (error class names kept)", "session/participant ids (hashed)",
                "raw non-JSON result text",
            ],
            "redaction": "best-effort regexes for keys/tokens/home paths; queries are verbatim",
            "analysis": analysis,
            "caveats": [
                "flags are heuristics, not verdicts",
                "downstream_error is correlation only",
                "latency includes harness overhead",
            ],
        }
    )  # fmt: skip
    schema = (
        "# Context Hub session bundle: schema v" + str(SCHEMA_VERSION) + "\n\n" + FIELDS_MD
        + "\n## Flag glossary (severity weight)\n\n"
        + "\n".join(f"- `{k}` ({f.weight}): {f.glossary}" for k, f in FLAGS.items())
        + "\n"
    )  # fmt: skip
    files = {
        "manifest.json": json.dumps(manifest, indent=2).encode(),
        "SCHEMA.md": schema.encode(),
        "calls.jsonl": "".join(json.dumps(r) + "\n" for r in share_calls).encode(),
        "sessions.jsonl": "".join(json.dumps(r) + "\n" for r in share_sessions).encode(),
    }
    files["report.md"] = expected_report(files)
    try:  # what extract writes is what ingest accepts and the leak check passes, or nothing is
        check_share(files)
    except ShareLeakError as exc:
        raise ShareLeakError(
            f"share bundle failed the leak check and was not kept: {exc}"
        ) from None
    return files, manifest


@dataclasses.dataclass
class ExtractResult:
    summary: dict[str, Any]
    share: Path
    tarball: Path
    sha256: str
    warnings: list[str]
    counts: dict[str, Any]  # the bundle manifest's counts (``bundle.has_content`` reads them)


def _repacked(files: dict[str, bytes]) -> dict[str, bytes]:
    """The bundle ``files`` with row counts re-derived, dead refs pruned and ``report.md``
    regenerated. Pure: raises ``BundleError`` on a malformed manifest or row, writes nothing."""
    manifest = decode_manifest(files.get("manifest.json"))
    rows = jsonl_rows(files, "calls.jsonl")
    sessions = jsonl_rows(files, "sessions.jsonl")
    manifest["counts"] = {**manifest["counts"], **row_counts(rows, sessions)}
    prune_refs(manifest["analysis"], {r["ref"] for r in rows})
    new = {**files, "manifest.json": json.dumps(manifest, indent=2).encode()}
    new["report.md"] = expected_report(new)
    return new


def repack(out_dir: Path) -> tuple[Path, str]:
    """Rebuild ``share.tar.gz`` from an (edited) ``out_dir/share/``.

    share/ is read once through the one reader (``sharedir.read_share``, as ``gist`` and ``ingest``
    read it: a missing or symlinked share/ or bundle file is refused before anything else happens). Every row must pass the bundle
    contract's row validator, the manifest's row counts are re-derived from the rows that remain,
    and ``report.md`` is regenerated from ``calls.jsonl`` and ``manifest.json`` rather than
    patched, so a call deleted from ``calls.jsonl`` disappears from everything derived from it.
    The result must pass ``check_share`` (the leak check and the validator ``ingest`` runs) before
    anything is written: a refused repack leaves share/ and the tarball as they were.
    """
    refuse_unsafe_outputs(out_dir)
    try:
        files = read_share(out_dir / SHARE_DIR)
        new = _repacked(files)
        check_share(new)
    except ShareLeakError as exc:
        raise ValueError(
            f"cannot repack: the bundle still holds a secret or local path ({exc}); "
            "remove it from the file named and run repack again"
        ) from None
    except BundleError as exc:
        raise ValueError(f"cannot repack: {exc}") from None
    with SafeDir.open(out_dir) as out, out.child(SHARE_DIR) as share:
        share.write("manifest.json", new["manifest.json"])
        share.write("report.md", new["report.md"])
        return write_tarball(out, new)


def session_date(start: Any, path: Path) -> str:
    """The ``YYYY-MM-DD`` a session started, for ``--since``: the first ten characters of its start
    timestamp when that is a string that parses as one, otherwise (missing, not a string, not a
    timestamp) the transcript file's modification date in UTC."""
    if isinstance(start, str) and parse_ts(start) is not None:
        return start[:10]
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).strftime("%Y-%m-%d")


_DATE_DIRS = (re.compile(r"[0-9]{4}"), re.compile(r"[0-9]{2}"), re.compile(r"[0-9]{2}"))


def participant_label(root: Path, rel: Path) -> str:
    """The participant a transcript at ``root / rel`` belongs to.

    One sub-directory per participant when collecting (``collected/<person>/...``): the first
    directory between the input root and the file, and a file directly under the root gets the
    root's name. Two layouts nest without naming a person, and their files belong to the input
    root's own participant:

    * a Claude Code project directory holds ``<session-id>/subagents/...`` (that first component is
      a session): labelled by the root's name;
    * Codex stores sessions under ``YYYY/MM/DD/``, and the input may be the sessions directory or
      any of its year, month or day directories (``-i ~/.codex/sessions/2026/11``): when the root's
      trailing date components and the file's leading ones together spell ``YYYY/MM/DD``, the label
      is the name of the first ancestor of the root that is not a date component (``sessions``).
    """
    dirs = rel.parts[:-1]
    names = root.absolute().parts  # `-i 2026` from inside `sessions` has `sessions` above it
    for k in range(len(_DATE_DIRS) + 1):  # k date components at the end of the root itself
        tail = names[len(names) - k :] if k else ()
        date = (*tail, *dirs[: len(_DATE_DIRS) - k])
        if len(names) > k and len(date) == len(_DATE_DIRS):
            if all(rx.fullmatch(d) for rx, d in zip(_DATE_DIRS, date)):
                return names[len(names) - k - 1] if k else root.name
    if not dirs or (len(dirs) > 1 and dirs[1] == "subagents"):
        return root.name
    return dirs[0]


def run_extract(
    inputs: Sequence[Path], out: Path, *, anonymize: bool = False, since: str | None = None
) -> ExtractResult:
    """Extract every transcript under ``inputs`` into ``out`` and build the share bundle."""
    for root in inputs:
        if not root.is_dir():
            raise ValueError(f"not a directory: {root.name or root}")
    refuse_extract_target(out, inputs)
    refuse_unsafe_outputs(out)
    sessions: list[dict[str, Any]] = []
    all_calls: list[dict[str, Any]] = []
    warnings: list[str] = []
    aliases: dict[str, str] = {}
    for root_no, root in enumerate(inputs):
        found = sorted(p for p in root.rglob("*") if p.is_file() and p.suffix in TEXT_SUFFIXES)
        for file_no, f in enumerate(found):
            rel = f.relative_to(root)
            if NOT_SESSION_DIRS.intersection(rel.parts[:-1]) or f.name.endswith(
                NOT_SESSION_SUFFIXES
            ):
                continue
            label = participant_label(root, rel)
            if anonymize:  # sequential aliases: nothing derived from the label survives
                label = aliases.setdefault(label, f"participant-{len(aliases) + 1}")
            try:
                # Unique per file and opaque (no path or label, so --anonymize holds locally too).
                s, c = process_session(f, label, f"file-{root_no}-{file_no}")
            except Exception as exc:  # one bad file must not sink the batch
                warnings.append(f"skipped {f.name}: {type(exc).__name__}")
                continue
            if s["tool_calls_total"] == 0 and s.get("fidelity") != "text_scan":
                continue
            if since and session_date(s.get("start"), f) < since:
                continue
            sessions.append(s)
            all_calls.extend(c)

    link_parents(sessions)
    annotate_calls(all_calls)

    flag_totals: Counter[str] = Counter()
    tool_totals: Counter[str] = Counter()
    for s in sessions:
        flag_totals.update(s["flag_counts"])
        tool_totals.update(s["hub_calls_by_tool"])
    summary = {
        "sessions": len(sessions),
        "participants": len({s["participant"] for s in sessions}),
        "hub_available": sum(s["hub_available"] for s in sessions),
        "hub_used": sum(s["hub_used"] for s in sessions),
        "pipecat_work": sum(s["pipecat_work"] for s in sessions),
        "missed_opportunity": sum(s["missed_opportunity"] for s in sessions),
        "hub_calls": sum(s["hub_calls"] for s in sessions),
        "calls_by_tool": dict(tool_totals),
        "flag_totals": dict(flag_totals),
        "by_harness": dict(Counter(s["harness"] for s in sessions)),
        "needs_manual_read": sum(bool(s.get("needs_manual_read")) for s in sessions),
        "sessions_with_issues": sum(bool(s["issues"]) for s in sessions),
    }
    files, manifest = build_share_files(
        summary, sessions, all_calls, {"since": since, "anonymized": anonymize}
    )
    summary["analysis"] = manifest["analysis"]
    # Nothing is written before the share bundle has passed every check (a failed build leaves no
    # local copy of the participant's text behind). The two files `discard` recognises extract
    # output by go first.
    with SafeDir.open(out, create=True) as d, d.child(SHARE_DIR, create=True) as share:
        d.write("summary.json", json.dumps(summary, indent=2).encode())
        share.write("manifest.json", files["manifest.json"])
        for name in BUNDLE_FILES:
            if name != "manifest.json":
                share.write(name, files[name])
        d.write("sessions.jsonl", "".join(json.dumps(r) + "\n" for r in sessions).encode())
        d.write("calls.jsonl", "".join(json.dumps(r) + "\n" for r in all_calls).encode())
        tar_path, digest = write_tarball(d, files)
    return ExtractResult(summary, share.path, tar_path, digest, warnings, manifest["counts"])
