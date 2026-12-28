"""Opt-in load benchmark of ``serve --transport http``.

Run with ``just benchmark-http-load``, or:
  PIPECAT_HUB_ENABLE_HTTP_LOAD_BENCHMARK=1 \
    uv run pytest tests/benchmarks/test_http_load.py -m benchmark -v -s

Needs a built default index and cached model weights, and fails without them.
It only reads the index. Run it on an otherwise idle machine.
``PIPECAT_HUB_HTTP_LOAD_SECS`` sets the seconds per step (default 20) and
``PIPECAT_HUB_HTTP_LOAD_CLIENTS`` the client counts (default ``1,4,16,100``).

There are two passes, a search wait long enough to queue everything and then the
default, each in two mixes. Every pass and mix gets a new server process, so that
peak memory belongs to it. Every search started in a step counts, also when it
finishes after the step: dropping those would hide the longest waits. Searches
per second covers only the ones that finish inside the step.

Clients start spread over a few seconds and vary their pause after a retry
answer. In lockstep, 100 of them time out and retry in the same instant, which
measures that burst and not a busy server.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import math
import os
import platform
import random
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from pipecat_context_hub.server.search_limit import BUSY_MESSAGE

_ENABLE_ENV = "PIPECAT_HUB_ENABLE_HTTP_LOAD_BENCHMARK"
_SECS_ENV = "PIPECAT_HUB_HTTP_LOAD_SECS"
_CLIENTS_ENV = "PIPECAT_HUB_HTTP_LOAD_CLIENTS"
_DEFAULT_SECS = 20.0
_DEFAULT_CLIENTS = "1,4,16,100"

_PROTOCOL = "2026-07-28"
_QUEUE_ALL_WAIT_SECS = 600
_RETRY_PAUSE_SECS = (0.5, 1.5)
_START_SPREAD_SECS = 5.0
_PROBE_INTERVAL_SECS = 0.5
_RSS_INTERVAL_SECS = 0.2
_REQUEST_TIMEOUT_SECS = _QUEUE_ALL_WAIT_SECS + 300
_STARTUP_TIMEOUT_SECS = 300
_STOP_TIMEOUT_SECS = 30
_SHOWN_FAILURES = 5
_MIXES = ("single", "one in four five-concept")

_SINGLE_SEARCHES: tuple[tuple[str, str], ...] = (
    ("search_docs", "how do I create a pipeline"),
    ("search_api", "PipelineTask parameters"),
    ("search_examples", "voice bot with Daily transport"),
    ("get_code_snippet", "handle a user interruption"),
    ("search_docs", "configure voice activity detection"),
    ("search_api", "DeepgramSTTService settings"),
    ("search_examples", "function calling with OpenAI"),
    ("get_code_snippet", "write a custom frame processor"),
    ("search_docs", "speech to speech with Gemini Live"),
    ("search_api", "LLMContext add message"),
    ("search_examples", "Twilio phone call bot"),
    ("get_code_snippet", "send a text frame to the TTS service"),
    ("search_docs", "deploy a bot to Pipecat Cloud"),
    ("search_api", "ElevenLabsTTSService constructor"),
    ("search_examples", "idle user timeout"),
    ("get_code_snippet", "record the conversation audio"),
    ("search_docs", "smart turn detection"),
    ("search_api", "DailyParams audio settings"),
    ("search_examples", "multilingual voice agent"),
    ("get_code_snippet", "switch services while the pipeline runs"),
    ("search_docs", "metrics and observability for latency"),
    ("search_api", "FrameProcessor push_frame"),
    ("search_examples", "vision bot that describes images"),
    ("get_code_snippet", "summarize a long conversation context"),
)

_FIVE_CONCEPT_SEARCHES: tuple[tuple[str, str], ...] = (
    ("search_docs", "TTS + STT + turn detection + transports + metrics"),
    ("search_api", "PipelineTask + FrameProcessor + LLMContext + DailyParams + VADParams"),
    ("search_examples", "function calling + Gemini + Twilio + recording + idle timeout"),
    ("get_code_snippet", "interruptions + user idle + end call + transcripts + wake word"),
    ("search_docs", "WebRTC + telephony + websockets + deployment + scaling"),
    ("search_api", "DeepgramSTTService + CartesiaTTSService + OpenAILLMService + Frame + Pipeline"),
    ("search_examples", "avatar + vision + RAG + multilingual + push to talk"),
    ("get_code_snippet", "custom serializer + audio filter + mixer + observer + heartbeat"),
)


@dataclass
class _Step:
    mix: str
    clients: int
    secs: float
    latencies: list[float] = field(default_factory=list)
    in_step: int = 0
    retries: int = 0
    failures: list[str] = field(default_factory=list)
    probes: dict[str, list[float]] = field(
        default_factory=lambda: {"tools/list": [], "get_hub_status": []}
    )
    peak_rss_bytes: int = 0


def _percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def _millis(values: list[float], fraction: float) -> str:
    return f"{_percentile(values, fraction) * 1000:.0f}" if values else "-"


def _searches(mix: str) -> Iterator[tuple[str, str]]:
    singles = itertools.cycle(_SINGLE_SEARCHES)
    fives = itertools.cycle(_FIVE_CONCEPT_SEARCHES)
    for number in itertools.count(1):
        yield next(fives) if mix == _MIXES[1] and number % 4 == 0 else next(singles)


async def _post(
    client: httpx.AsyncClient, url: str, method: str, params: dict[str, Any]
) -> dict[str, Any]:
    """One self-contained request; returns its JSON-RPC result or raises."""
    headers = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": _PROTOCOL,
        "Mcp-Method": method,
    }
    if "name" in params:
        headers["Mcp-Name"] = params["name"]
    meta = {
        "io.modelcontextprotocol/protocolVersion": _PROTOCOL,
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "load-benchmark", "version": "1"},
    }
    response = await client.post(
        url,
        headers=headers,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": meta}},
    )
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code}: {response.text[:300]}")
    body = response.json()
    if "result" not in body:
        raise RuntimeError(f"no result: {response.text[:300]}")
    result: dict[str, Any] = body["result"]
    return result


async def _call_tool(
    client: httpx.AsyncClient, url: str, name: str, arguments: dict[str, Any]
) -> tuple[bool, str]:
    """``(is_error, text)`` of one tool call."""
    result = await _post(client, url, "tools/call", {"name": name, "arguments": arguments})
    return bool(result.get("isError")), str(result["content"][0]["text"])


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        limits=httpx.Limits(max_connections=None, max_keepalive_connections=None),
        timeout=_REQUEST_TIMEOUT_SECS,
        trust_env=False,
    )


def _has_results(reply: str) -> bool:
    body = json.loads(reply)
    return bool(body.get("hits") or body.get("snippets"))


async def _search_client(
    client: httpx.AsyncClient,
    url: str,
    searches: Iterator[tuple[str, str]],
    deadline: float,
    step: _Step,
) -> None:
    pending: tuple[str, str] | None = None
    await asyncio.sleep(random.uniform(0, min(_START_SPREAD_SECS, step.secs / 4)))
    while time.perf_counter() < deadline:
        name, text = pending or next(searches)
        pending = None
        argument = "intent" if name == "get_code_snippet" else "query"
        started = time.perf_counter()
        try:
            is_error, reply = await _call_tool(client, url, name, {argument: text})
        except Exception as exc:  # noqa: BLE001 - counted and reported
            is_error, reply = True, f"{type(exc).__name__}: {exc}"
        finished = time.perf_counter()
        if not is_error:
            if _has_results(reply):
                step.latencies.append(finished - started)
                step.in_step += finished <= deadline
            else:
                step.failures.append(f"{name}: nothing found for {text!r}")
            continue
        if reply == BUSY_MESSAGE:
            step.retries += 1
            pending = (name, text)
        else:
            step.failures.append(f"{name}: {reply[:500]}")
        await asyncio.sleep(random.uniform(*_RETRY_PAUSE_SECS))


async def _probe(url: str, deadline: float, step: _Step) -> None:
    # Its own connections, so a probe never waits behind a search in this process.
    async with _client() as client:
        while time.perf_counter() < deadline:
            round_started = time.perf_counter()
            for label in step.probes:
                started = time.perf_counter()
                try:
                    if label == "tools/list":
                        await _post(client, url, label, {})
                    else:
                        is_error, reply = await _call_tool(client, url, label, {})
                        if is_error:
                            raise RuntimeError(reply[:500])
                except Exception as exc:  # noqa: BLE001 - counted and reported
                    step.failures.append(f"{label}: {type(exc).__name__}: {exc}")
                else:
                    step.probes[label].append(time.perf_counter() - started)
            await asyncio.sleep(
                max(0.0, round_started + _PROBE_INTERVAL_SECS - time.perf_counter())
            )


async def _rss_bytes(pid: int) -> int:
    """The child's peak so far on Linux; its current resident size elsewhere."""
    if sys.platform == "linux":
        status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
        for line in status.splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1]) * 1024
        raise RuntimeError(f"/proc/{pid}/status has no VmHWM line")
    ps = await asyncio.create_subprocess_exec(
        "ps", "-o", "rss=", "-p", str(pid), stdout=asyncio.subprocess.PIPE
    )
    output, _ = await ps.communicate()
    return int(output.strip() or 0) * 1024


async def _watch_rss(pid: int, peak: list[int], stop: asyncio.Event) -> None:
    # Stopped by an event: cancelling could leave a `ps` behind the closed loop.
    while not stop.is_set():
        # A child that has gone fails the run through its requests.
        with contextlib.suppress(OSError):
            peak[0] = max(peak[0], await _rss_bytes(pid))
        await asyncio.sleep(_RSS_INTERVAL_SECS)


async def _run_steps(
    url: str, pid: int, mix: str, client_counts: list[int], secs: float
) -> list[_Step]:
    steps: list[_Step] = []
    searches = _searches(mix)
    peak = [0]
    stop = asyncio.Event()
    watcher = asyncio.create_task(_watch_rss(pid, peak, stop))
    try:
        for clients in client_counts:
            step = _Step(mix, clients, secs)
            async with _client() as client:
                deadline = time.perf_counter() + secs
                await asyncio.gather(
                    _probe(url, deadline, step),
                    *(
                        _search_client(client, url, searches, deadline, step)
                        for _ in range(clients)
                    ),
                )
            step.peak_rss_bytes = peak[0]
            steps.append(step)
    finally:
        stop.set()
        await watcher
    return steps


async def _status(url: str) -> dict[str, Any]:
    async with _client() as client:
        is_error, text = await _call_tool(client, url, "get_hub_status", {})
    assert not is_error, f"get_hub_status failed: {text}"
    status: dict[str, Any] = json.loads(text)
    return status


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.contextmanager
def _server(work_dir: Path, env: dict[str, str]) -> Iterator[tuple[str, int]]:
    """Run ``serve --transport http``; yields its URL and process id."""
    port = _free_port()
    log_path = work_dir / f"server-{port}.log"
    command = [sys.executable, "-m", "pipecat_context_hub.cli", "serve"]
    command += ["--transport", "http", "--port", str(port)]
    with log_path.open("wb") as log:
        process = subprocess.Popen(
            command,
            cwd=work_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
        )

    def tail() -> str:
        return log_path.read_text(encoding="utf-8", errors="replace")[-4000:]

    try:
        give_up = time.monotonic() + _STARTUP_TIMEOUT_SECS
        while "Listening on" not in log_path.read_text(encoding="utf-8", errors="replace"):
            if process.poll() is not None:
                pytest.fail(f"server exited with {process.returncode}:\n{tail()}")
            if time.monotonic() > give_up:
                pytest.fail(f"server not listening after {_STARTUP_TIMEOUT_SECS}s:\n{tail()}")
            time.sleep(0.1)
        yield f"http://127.0.0.1:{port}/mcp", process.pid
        assert process.poll() is None, f"server died during the run:\n{tail()}"
        process.terminate()
        code = process.wait(timeout=_STOP_TIMEOUT_SECS)
        assert code == 0, f"server exited with {code} after SIGTERM:\n{tail()}"
    finally:
        process.terminate()
        try:
            process.wait(timeout=_STOP_TIMEOUT_SECS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _machine() -> str:
    description = f"{platform.platform()}, {platform.machine()}"
    if sys.platform == "darwin":
        brand = subprocess.run(
            ["sysctl", "-n", "machdep.cpu.brand_string"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        if brand:
            description = f"{brand}, {description}"
    return description


def _load_average() -> str:
    return ", ".join(f"{value:.2f}" for value in os.getloadavg())


def _print_table(title: str, steps: list[_Step]) -> None:
    print(f"\n### {title}\n")
    print(
        "| Mix | Clients | Searches/s | p50 ms | p95 ms | Results | Retry answers "
        "| Retry share | Other | tools/list p95 ms | get_hub_status p95 ms | Peak RSS MB |"
    )
    print("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for step in steps:
        results = len(step.latencies)
        answers = results + step.retries + len(step.failures)
        share = f"{step.retries / answers * 100:.1f}%" if answers else "-"
        print(
            f"| {step.mix} | {step.clients} | {step.in_step / step.secs:.1f} "
            f"| {_millis(step.latencies, 0.5)} | {_millis(step.latencies, 0.95)} "
            f"| {results} | {step.retries} | {share} | {len(step.failures)} "
            f"| {_millis(step.probes['tools/list'], 0.95)} "
            f"| {_millis(step.probes['get_hub_status'], 0.95)} "
            f"| {step.peak_rss_bytes / 1024**2:.0f} |"
        )


@pytest.mark.benchmark
def test_http_load(tmp_path: Path) -> None:
    if os.environ.get(_ENABLE_ENV, "").strip() not in {"1", "true", "yes"}:
        pytest.skip(f"Set {_ENABLE_ENV}=1 to run the HTTP load benchmark.")
    if sys.platform == "win32":
        pytest.skip("the HTTP server's index and process handling are POSIX only")

    from pipecat_context_hub.services import onnx_backend
    from pipecat_context_hub.shared.config import HubConfig

    secs = float(os.environ.get(_SECS_ENV, "") or _DEFAULT_SECS)
    counts = os.environ.get(_CLIENTS_ENV, "") or _DEFAULT_CLIENTS
    client_counts = [int(count) for count in counts.split(",")]
    config = HubConfig()
    for model_name in (config.embedding.model_name, config.reranker.cross_encoder_model):
        if not onnx_backend.is_model_cached(model_name):
            pytest.fail(f"weights for {model_name} are not cached; run `refresh` first")

    # The children see no setting of this shell or of a config file, so the
    # defaults are what is measured.
    base_env = {k: v for k, v in os.environ.items() if not k.startswith("PIPECAT_HUB_")}
    base_env.update(
        {
            "PIPECAT_HUB_CONFIG_FILE": str(tmp_path / "no-config.toml"),
            "PIPECAT_HUB_DATA_DIR": str(config.storage.data_dir.expanduser().resolve()),
        }
    )
    default_wait = config.server.effective_search_wait_secs
    search_limit = config.server.effective_max_concurrent_searches
    passes: tuple[tuple[str, dict[str, str]], ...] = (
        (
            f"Search wait {_QUEUE_ALL_WAIT_SECS} s (queue everything)",
            {"PIPECAT_HUB_SEARCH_WAIT_SECS": str(_QUEUE_ALL_WAIT_SECS)},
        ),
        (f"Default search wait ({default_wait:g} s)", {}),
    )

    load_before = _load_average()
    records = 0
    all_steps: list[_Step] = []
    for title, extra_env in passes:
        pass_steps: list[_Step] = []
        for mix in _MIXES:
            with _server(tmp_path, base_env | extra_env) as (url, pid):
                status = asyncio.run(_status(url))
                records = status["total_records"]
                assert records, "the index is empty; run `refresh` first"
                assert status["reranker_enabled"], "the server runs without its reranker"
                steps = asyncio.run(_run_steps(url, pid, mix, client_counts, secs))
                status = asyncio.run(_status(url))
                assert status["reranker_enabled"], "the server lost its reranker under load"
            for step in steps:
                assert step.latencies or step.failures, f"no results: {step}"
                if extra_env or step.clients <= search_limit:
                    assert not step.retries, f"searches turned away with slots free: {step}"
            pass_steps += steps
        _print_table(title, pass_steps)
        all_steps += pass_steps

    rss_method = (
        "the server's VmHWM"
        if sys.platform == "linux"
        else f"sampled with ps every {_RSS_INTERVAL_SECS:g} s from when the server listens"
    )
    print(
        f"\nMachine: {_machine()}, {os.cpu_count()} CPUs. "
        f"Load average before: {load_before}; after: {_load_average()}.\n"
        f"Settings: {secs:g} s per step, clients {counts}, {records} index records, "
        f"search limit {search_limit}, "
        f"default search wait {default_wait:g} s, "
        f"embedding model {config.embedding.model_name}, "
        f"reranker {config.reranker.cross_encoder_model}.\n"
        f"Peak RSS is per server process, so it includes the earlier steps of its mix; "
        f"{rss_method}."
    )

    failures = [
        f"{step.mix}, {step.clients} clients: {failure}"
        for step in all_steps
        for failure in step.failures
    ]
    assert not failures, f"{len(failures)} other outcomes, first ones:\n" + "\n".join(
        failures[:_SHOWN_FAILURES]
    )
