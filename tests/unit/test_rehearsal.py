"""The local rehearsal: its settings agree, and it cleans up. Starts no hub and no HAProxy."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest

REHEARSAL = Path(__file__).resolve().parents[2] / "rehearsal"
CONFIG = (REHEARSAL / "haproxy.cfg").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def rehearse() -> ModuleType:
    spec = importlib.util.spec_from_file_location("rehearse", REHEARSAL / "rehearse.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _map() -> dict[str, str]:
    lines = (REHEARSAL / "versions.map").read_text(encoding="utf-8").splitlines()
    return dict(line.split() for line in lines if line and not line.startswith("#"))


def test_every_hub_is_in_the_proxy_settings(rehearse: ModuleType) -> None:
    servers = set()
    for section in re.split(r"^backend ", CONFIG, flags=re.M)[1:]:
        backend = section.split()[0]
        for name, port in re.findall(r"^\s+server (\w+) 127\.0\.0\.1:(\d+)", section, flags=re.M):
            servers.add((f"{backend}/{name}", int(port)))
    assert servers == {(name, port) for name, _, port in rehearse.HUBS}


def test_each_address_leads_to_hubs_of_its_version(rehearse: ModuleType) -> None:
    versions: dict[str, set[str]] = {}
    for name, version, _ in rehearse.HUBS:
        versions.setdefault(name.partition("/")[0], set()).add(version)
    expected = {path: {version} for path, version in rehearse.ROUTES.items()}
    assert {path: versions[backend] for path, backend in _map().items()} == expected


def test_the_proxy_listens_where_the_script_expects_it(rehearse: ModuleType) -> None:
    binds = re.findall(r"^frontend (\w+)\n\s+bind (\S+)$", CONFIG, flags=re.M)
    assert len(binds) == len(re.findall(r"^\s*bind ", CONFIG, flags=re.M))
    assert {name: f"http://{address}" for name, address in binds} == {
        "hub": rehearse.FRONT,
        "stats": rehearse.STATS,
    }
    assert [int(address.split(":")[1]) for _, address in binds] == list(rehearse.PROXY_PORTS)


def test_a_hub_stays_away_until_haproxy_has_noticed(rehearse: ModuleType) -> None:
    (found,) = re.findall(r"default-server check inter (\d+)s fall (\d+)", CONFIG)
    interval, failures = map(int, found)
    assert rehearse.RESTART_SECS > interval * (failures + 1)


def test_the_404_answer_names_every_address() -> None:
    (answer,) = re.findall(r"return status 404 .*", CONFIG)
    assert set(re.findall(r"/[\w.]+/mcp", answer)) == _map().keys()


def test_up_refuses_a_port_in_use(
    rehearse: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A hub left from an earlier run must not answer for the new one."""
    monkeypatch.setattr(shutil, "which", lambda _name: "haproxy")
    monkeypatch.setattr(rehearse, "PROXY_PORTS", ())
    with socket.create_server(("127.0.0.1", 0)) as leftover:
        port = leftover.getsockname()[1]
        monkeypatch.setattr(rehearse, "HUBS", (("hub_latest/a", "latest", port),))
        with pytest.raises(SystemExit, match=f"in use: port {port}"):
            rehearse.up(tmp_path / "run")
    assert not (tmp_path / "run").exists()


# -- up ------------------------------------------------------------------------

posix = pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="POSIX signals")
SIGNALS = ("SIGINT", "SIGTERM", "SIGHUP")


@pytest.fixture
def default_signals() -> Iterator[None]:
    signals = [getattr(signal, name) for name in SIGNALS]
    before = {sig: signal.getsignal(sig) for sig in signals}
    for sig in signals:
        signal.signal(sig, signal.SIG_DFL)
    yield
    for sig, handler in before.items():
        signal.signal(sig, handler)


@posix
@pytest.mark.parametrize("first", SIGNALS)
@pytest.mark.parametrize("second", SIGNALS)
def test_a_signal_ends_a_wait_and_nothing_else(
    rehearse: ModuleType, default_signals: None, first: str, second: str
) -> None:
    pause = rehearse.stop_on_signals()
    pause(0)
    signal.raise_signal(getattr(signal, first))  # neither may raise here
    signal.raise_signal(getattr(signal, second))
    with pytest.raises(rehearse.Stopped):
        rehearse.wait_until(lambda: False, "nothing", pause)


@posix
def test_nohup_still_works(rehearse: ModuleType, default_signals: None) -> None:
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    pause = rehearse.stop_on_signals()
    signal.raise_signal(signal.SIGHUP)
    pause(0)


class FakeProcess:
    """A process that ends when it is told to."""

    def __init__(self, name: str, pid: int) -> None:
        self.name, self.pid = name, pid
        self.returncode: int | None = None
        self.stubborn = False
        self.polls_left = 1000

    def poll(self) -> int | None:
        self.polls_left -= 1
        if self.polls_left < 0:
            self.returncode = self.returncode or 1  # no test runs forever
        return self.returncode

    def terminate(self) -> None:
        if self.stubborn:
            raise PermissionError("terminate")
        self.returncode = self.returncode or -15

    def kill(self) -> None:
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            raise subprocess.TimeoutExpired(self.name, timeout or 0)
        return self.returncode


class Machine:
    """What `up` starts, and what the test does at each start."""

    def __init__(self, rehearse: ModuleType) -> None:
        self.names = {str(port): name for name, _, port in rehearse.HUBS}
        self.started: list[FakeProcess] = []
        self.at_start: Callable[[FakeProcess], object] = lambda _process: None

    def popen(self, argv: list[str], **_options: Any) -> FakeProcess:
        name = self.names.get(argv[-1], "haproxy")
        self.started.append(process := FakeProcess(name, 1000 + len(self.started)))
        if name == "haproxy":
            process.polls_left = 10
        self.at_start(process)
        return process


RELEASES = {
    "latest": ("1.19.0", 0),
    "head": ("1.19.0", 5),
    "1.19": ("1.19.0", 0),
    "1.18": ("1.18.0", 0),
}


@pytest.fixture
def machine(rehearse: ModuleType, monkeypatch: pytest.MonkeyPatch) -> Machine:
    machine = Machine(rehearse)
    versions = {f"http://127.0.0.1:{port}/mcp": version for _, version, port in rehearse.HUBS}

    def status(_client: object, url: str, *_call: object) -> dict[str, object]:
        release, ahead = RELEASES[versions[url]]
        return {
            "indexed_framework_version": f"v{release}",
            "indexed_framework_commits_ahead": ahead,
        }

    monkeypatch.setenv(rehearse.DATABASE_URL_ENV, "postgresql://nowhere/none")
    monkeypatch.setattr(shutil, "which", lambda _name: "haproxy")
    monkeypatch.setattr(subprocess, "Popen", machine.popen)
    monkeypatch.setattr(rehearse, "refuse_ports_in_use", lambda _run_dir: None)
    monkeypatch.setattr(rehearse, "published_releases", lambda _run_dir: RELEASES)
    monkeypatch.setattr(rehearse, "call", status)
    monkeypatch.setattr(rehearse, "servers", lambda _client: {"any": {"status": "UP"}})
    monkeypatch.setattr(rehearse.wait_until, "__defaults__", (2.0,))
    return machine


PROCESSES = ("hub_latest/a", "hub_latest/b", "hub_head/a", "hub_1_19/a", "hub_1_18/a", "haproxy")


def _assert_clean(machine: Machine, run_dir: Path) -> None:
    assert [process.name for process in machine.started if process.poll() is None] == []
    assert list(run_dir.glob("*.pid")) == []


@posix
@pytest.mark.parametrize("during", PROCESSES)
def test_a_signal_while_a_process_starts_leaves_nothing_running(
    rehearse: ModuleType, default_signals: None, machine: Machine, tmp_path: Path, during: str
) -> None:
    def interrupt(process: FakeProcess) -> None:
        if process.name == during:
            signal.raise_signal(signal.SIGINT)
            signal.raise_signal(signal.SIGHUP)

    machine.at_start = interrupt
    rehearse.up(tmp_path)
    assert during in [process.name for process in machine.started]
    _assert_clean(machine, tmp_path)


@posix
@pytest.mark.parametrize("name", PROCESSES)
def test_a_process_that_exits_at_once_ends_up_at_once(
    rehearse: ModuleType,
    default_signals: None,
    machine: Machine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    def fail(process: FakeProcess) -> None:
        if process.name == name:
            process.returncode = 1

    def refused(_client: object) -> None:
        raise httpx.ConnectError("refused")

    machine.at_start = fail
    if name == "haproxy":
        monkeypatch.setattr(rehearse, "servers", refused)
    with pytest.raises(SystemExit, match=f"{name} exited"):
        rehearse.up(tmp_path)
    _assert_clean(machine, tmp_path)


@posix
def test_cleanup_reaches_every_process(
    rehearse: ModuleType,
    default_signals: None,
    machine: Machine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if a pid file cannot be written, a process cannot be told, and signals come."""
    terminate = FakeProcess.terminate

    def interrupted(process: FakeProcess) -> None:
        signal.raise_signal(signal.SIGINT)
        terminate(process)

    def full_disk(_source: Path, target: Path) -> None:
        if "hub_head" in target.name:
            raise OSError("disk full")

    def first_is_stubborn(process: FakeProcess) -> None:
        process.stubborn = len(machine.started) == 1

    monkeypatch.setattr(FakeProcess, "terminate", interrupted)
    monkeypatch.setattr(os, "replace", full_disk)
    machine.at_start = first_is_stubborn
    with pytest.raises(OSError, match="disk full"):
        rehearse.up(tmp_path)
    assert len(machine.started) == 3
    _assert_clean(machine, tmp_path)


@posix
def test_up_refuses_a_hub_that_answers_for_another_version(
    rehearse: ModuleType,
    default_signals: None,
    machine: Machine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status = rehearse.call

    def second_latest_is_old(client: object, url: str, *call: object) -> Any:
        answer = status(client, url, *call)
        return answer | ({"indexed_framework_version": "v1.18.0"} if ":8122/" in url else {})

    monkeypatch.setattr(rehearse, "call", second_latest_is_old)
    with pytest.raises(SystemExit, match=r":8122/mcp answers from \('1.18.0', 0\)"):
        rehearse.up(tmp_path)
    _assert_clean(machine, tmp_path)


def test_a_pid_file_names_a_running_hub_or_is_gone(
    rehearse: ModuleType, machine: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The supervisor starts each hub again after the delay, one independent of the other."""
    clock = 0.0
    monkeypatch.setattr(rehearse, "time", SimpleNamespace(monotonic=lambda: clock))
    replaced = []
    replace = os.replace

    def complete(source: Path, target: Path) -> None:
        replaced.append(source.read_text())
        replace(source, target)

    monkeypatch.setattr(os, "replace", complete)
    processes: dict[str, Any] = {}
    for hub in rehearse.HUBS:
        rehearse.start_hub(processes, *hub, tmp_path)
    processes["haproxy"] = FakeProcess("haproxy", 1)
    a, b = "hub_latest/a", "hub_latest/b"
    exits = {0.5: a, 2.0: b}
    back: dict[str, float] = {}

    def pause(secs: float) -> None:
        nonlocal clock
        for name, process in processes.items():
            if name != "haproxy":
                named = rehearse.running_pid(tmp_path, name)
                assert named == (process.pid if process.poll() is None else None)
            if name in exits.values() and process.pid >= 1005:
                back.setdefault(name, clock)
        clock += secs
        if clock in exits:
            processes[exits[clock]].returncode = -9
        if clock > 10:
            processes["haproxy"].returncode = 1

    with pytest.raises(SystemExit, match="HAProxy exited"):
        rehearse.supervise(processes, tmp_path, pause)
    assert back == {a: 0.5 + rehearse.RESTART_SECS, b: 2.0 + rehearse.RESTART_SECS}
    assert replaced == [str(process.pid) for process in machine.started]


# -- check ---------------------------------------------------------------------


@pytest.mark.parametrize("ahead", [0, 5])
def test_the_versions_come_from_the_database(
    rehearse: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ahead: int
) -> None:
    listed = {
        "latest": "1.19",
        "versions": {
            "1.19": {"pipecat_version": "1.19.0", "build": "x"},
            "1.20": {"pipecat_version": "1.20.0", "build": None},
            "head": {"pipecat_version": "1.19.0", "build": "y", "commits_ahead": ahead},
        },
    }
    answer = SimpleNamespace(returncode=0, stdout=json.dumps(listed))
    monkeypatch.setenv(rehearse.DATABASE_URL_ENV, "postgresql://nowhere/none")
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_options: answer)
    release = ("1.19.0", 0)
    assert rehearse.published_releases(tmp_path) == {
        "1.19": release,
        "latest": release,
        "head": ("1.19.0", ahead),
    }


@pytest.mark.parametrize(
    ("version", "listed", "answer", "fits"),
    [
        ("head", ("1.19.0", 0), ("v1.19.0", 0), True),
        ("head", ("1.19.0", 5), ("v1.19.0", 5), True),
        ("head", ("1.19.0", 5), ("v1.19.0", 4), False),
        ("head", ("1.19.0", 0), ("v1.19.0", None), False),
        ("latest", ("1.19.0", 0), ("v1.19.0", 0), True),
        ("latest", ("1.19.0", 0), ("v1.19.0", 3), False),
        ("latest", ("1.19.0", 0), ("v1.18.0", 0), False),
    ],
)
def test_a_hub_must_answer_from_the_listed_commit(
    rehearse: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    listed: tuple[str, int],
    answer: tuple[str, int | None],
    fits: bool,
) -> None:
    status = dict(
        zip(("indexed_framework_version", "indexed_framework_commits_ahead"), answer, strict=True)
    )
    monkeypatch.setattr(rehearse, "call", lambda *_call: status)
    if fits:
        rehearse.check_version(None, "url", version, {version: listed})
    else:
        with pytest.raises(SystemExit, match="url answers from"):
            rehearse.check_version(None, "url", version, {version: listed})


def test_check_asks_every_hub_and_every_address(
    rehearse: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = []

    def call(_client: object, url: str, tool: str, _arguments: object) -> dict[str, Any]:
        if tool == "search_api":
            return {"hits": [] if "1.18" in url else [rehearse.NEW_IN_1_19]}
        asked.append(url)
        version = {f"http://127.0.0.1:{port}/mcp": name for _, name, port in rehearse.HUBS} | {
            rehearse.FRONT + route: name for route, name in rehearse.ROUTES.items()
        }
        release, ahead = RELEASES[version[url]]
        return {
            "indexed_framework_version": f"v{release}",
            "indexed_framework_commits_ahead": ahead,
        }

    monkeypatch.setattr(rehearse, "call", call)
    client = SimpleNamespace(post=lambda *_args, **_options: SimpleNamespace(status_code=404))
    rehearse.check_routes(client, RELEASES)
    assert len(asked) == len(set(asked)) == len(rehearse.HUBS) + len(rehearse.ROUTES)


@pytest.mark.parametrize("fails", ["nothing", "body", "drain", "both"])
@pytest.mark.parametrize("error", [RuntimeError, SystemExit, KeyboardInterrupt])
def test_a_drained_hub_always_comes_back(
    rehearse: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    fails: str,
    error: type[BaseException],
) -> None:
    states = []

    def set_state(_run_dir: Path, _hub: str, state: str) -> None:
        states.append(state)
        if state == "drain" and fails == "drain":
            raise error("first")  # HAProxy can have accepted it already
        if state == "ready" and fails == "both":
            raise OSError("second")

    monkeypatch.setattr(rehearse, "set_state", set_state)

    def use() -> None:
        with rehearse.drained(Path(), "hub"):
            if fails in ("body", "both"):
                raise error("first")

    if fails == "nothing":
        use()
    else:
        with pytest.raises(error, match="first"):
            use()
    assert states == ["drain", "ready"]


class Setup:
    """A running setup in which hub a of /latest can be stopped."""

    def __init__(self, rehearse: ModuleType, run_dir: Path) -> None:
        self.rehearse, self.run_dir = rehearse, run_dir
        self.pid, self.status = 100, "UP"
        self.killed: list[int] = []
        self.calls = {"hub_latest/a": 0, "hub_latest/b": 0}
        self.errors: list[Exception] = []
        self.patience = 10.0
        self.exits_in_drain = self.idle_after_return = self.never_idle = False
        self.start()

    def start(self) -> None:
        self.pid += 1
        self.rehearse.pid_file(self.run_dir, "hub_latest/a").write_text(str(self.pid))

    def set_state(self, _run_dir: Path, _hub: str, state: str) -> None:
        self.status = "DRAIN" if state == "drain" else "UP"
        if state == "drain" and self.exits_in_drain:
            self.start()

    def kill(self, pid: int, _sig: int) -> None:
        self.killed.append(pid)
        if pid != self.pid:
            raise ProcessLookupError
        self.status = "DOWN"
        self.start()

    def servers(self, _client: object) -> dict[str, dict[str, str]]:
        status = self.status
        if status == "DOWN":
            self.status = "UP"
        busy = "1" if self.never_idle else "0"
        return {
            name: {"status": status, "scur": busy, "stot": str(count)}
            for name, count in self.calls.items()
        }

    def call(self, *_call: object) -> None:
        time.sleep(0.001)
        if self.errors:
            raise self.errors.pop()
        idle = self.status != "UP" or (self.killed and self.idle_after_return)
        for name in self.calls:
            if name == "hub_latest/b" or not idle:
                self.calls[name] += 1


@pytest.fixture
def setup(rehearse: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    if not hasattr(signal, "SIGKILL"):
        pytest.skip("POSIX signals")
    setup = Setup(rehearse, tmp_path)
    for name in ("set_state", "servers", "call"):
        monkeypatch.setattr(rehearse, name, getattr(setup, name))
    monkeypatch.setattr(os, "kill", setup.kill)
    wait_until = rehearse.wait_until

    def wait_briefly(
        condition: Callable[[], bool], what: str, pause: Callable[[float], None], _secs: float = 0
    ) -> None:
        wait_until(condition, what, pause, setup.patience)

    monkeypatch.setattr(rehearse, "wait_until", wait_briefly)
    return setup


def _lose_a_hub(setup: Setup, *, planned: bool) -> None:
    setup.rehearse.check_losing_a_hub(
        None, setup.run_dir, lambda _secs: time.sleep(0.001), planned=planned
    )


@pytest.mark.parametrize("planned", [True, False])
def test_losing_a_hub_passes(setup: Setup, planned: bool) -> None:
    _lose_a_hub(setup, planned=planned)
    assert setup.killed == [101]


def test_check_stops_the_hub_that_runs_after_the_drain(setup: Setup) -> None:
    setup.exits_in_drain = True
    _lose_a_hub(setup, planned=True)
    assert setup.killed == [102]


@pytest.mark.parametrize("planned", [True, False])
@pytest.mark.parametrize("file", [None, "99"])
def test_a_hub_that_does_not_run_is_a_clear_failure(
    setup: Setup, planned: bool, file: str | None
) -> None:
    path = setup.rehearse.pid_file(setup.run_dir, "hub_latest/a")
    path.unlink() if file is None else path.write_text(file)
    with pytest.raises(RuntimeError, match="hub_latest/a is not running"):
        _lose_a_hub(setup, planned=planned)
    assert setup.status == "UP"


def test_a_drain_that_takes_too_long_puts_the_hub_back(setup: Setup) -> None:
    setup.never_idle, setup.patience = True, 0.5
    with pytest.raises(SystemExit, match="its searches to end"):
        _lose_a_hub(setup, planned=True)
    assert setup.status == "UP"


@pytest.mark.parametrize("planned", [True, False])
def test_the_hub_must_serve_searches_when_it_is_back(setup: Setup, planned: bool) -> None:
    setup.idle_after_return, setup.patience = True, 0.5
    with pytest.raises(SystemExit, match="searches on both hubs"):
        _lose_a_hub(setup, planned=planned)


@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout(""),
        httpx.ConnectError("refused"),
        RuntimeError("tool error"),
        KeyError("content"),
        json.JSONDecodeError("Expecting value", "<html>", 0),
    ],
    ids=lambda error: type(error).__name__,
)
def test_every_failed_search_counts(setup: Setup, error: Exception) -> None:
    setup.errors = [error]
    with pytest.raises(AssertionError, match="failed searches: .+: 1}"):
        _lose_a_hub(setup, planned=True)


@pytest.mark.skipif(shutil.which("haproxy") is None, reason="haproxy is not installed")
def test_haproxy_accepts_the_settings() -> None:
    result = subprocess.run(
        ["haproxy", "-c", "-f", "haproxy.cfg"],
        cwd=REHEARSAL,
        # Not tmp_path: on macOS it is longer than HAProxy allows for a socket.
        env={**os.environ, "REHEARSAL_RUN_DIR": "/tmp"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
