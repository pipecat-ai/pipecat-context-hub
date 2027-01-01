"""The local rehearsal: its settings agree, it cleans up, and its checks can fail.

Starts no hub and no HAProxy.
"""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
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


def test_the_statistics_are_for_this_machine_only() -> None:
    """A web page that gives its own name this address must not read them."""
    stats = CONFIG.split("\nfrontend stats\n")[1]
    rules = re.findall(r"^    (http-request .*)$", stats, flags=re.M)
    assert rules[0] == (
        "http-request deny unless { req.hdr(host),field(1,:) -m str -i 127.0.0.1 localhost }"
    )


def test_python_optimize_removes_no_check() -> None:
    tree = ast.parse((REHEARSAL / "rehearse.py").read_text(encoding="utf-8"))
    assert [node.lineno for node in ast.walk(tree) if isinstance(node, ast.Assert)] == []


def test_no_request_goes_to_a_proxy(rehearse: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    with socket.create_server(("127.0.0.1", 0)) as server:

        def answer() -> None:
            connection, _ = server.accept()
            with connection:
                connection.recv(10_000)
                connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")

        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        with rehearse.http_client(timeout=5) as client:
            assert client.get(f"http://127.0.0.1:{server.getsockname()[1]}/").text == "ok"
        thread.join()
    # Nobody makes a client in another way.
    assert (REHEARSAL / "rehearse.py").read_text(encoding="utf-8").count("httpx.Client(") == 1


# -- up ------------------------------------------------------------------------

posix = pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="POSIX signals")
SIGNALS = ("SIGINT", "SIGTERM", "SIGHUP")


def _is_free(rehearse: ModuleType, run_dir: Path, lock: str) -> bool:
    with rehearse.locked(run_dir / lock) as held:
        return bool(held)


@posix
@pytest.mark.parametrize("command", ["up", "check"])
@pytest.mark.parametrize(
    ("mode", "mine", "safe"),
    [
        (0o700, True, True),
        (0o755, True, True),
        (0o775, True, False),
        (0o757, True, False),
        (0o1777, True, False),
        (0o700, False, False),
    ],
)
def test_the_run_directory_is_ours_alone(
    rehearse: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    mode: int,
    mine: bool,
    safe: bool,
) -> None:
    def next_step(_run_dir: Path) -> None:
        raise InterruptedError

    uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: uid if mine else uid + 1)
    monkeypatch.setattr(shutil, "which", lambda _name: "haproxy")
    monkeypatch.setattr(rehearse, "refuse_ports_in_use", next_step)
    monkeypatch.setattr(rehearse, "published_releases", next_step)
    tmp_path.chmod(mode)
    with pytest.raises(InterruptedError if safe else SystemExit, match=None if safe else "chmod"):
        getattr(rehearse, command)(tmp_path)
    assert safe or list(tmp_path.iterdir()) == []


@posix
@pytest.mark.parametrize("umask", [0o002, 0o000, 0o022])
def test_up_makes_a_private_run_directory(
    rehearse: ModuleType, default_signals: None, machine: Machine, tmp_path: Path, umask: int
) -> None:
    machine.at_start = lambda _process: signal.raise_signal(signal.SIGINT)
    before = os.umask(umask)
    try:
        rehearse.up(tmp_path / "run")
    finally:
        os.umask(before)
    assert (tmp_path / "run").stat().st_mode & 0o777 == 0o700


@contextlib.contextmanager
def _port(state: str) -> Iterator[int]:
    """A port on which something happened."""
    with socket.socket() as server:
        if state != "strict":
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if state == "shared":
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        server.bind(("0.0.0.0" if state == "everywhere" else "127.0.0.1", 0))
        port = server.getsockname()[1]
        if state in ("bound", "strict"):
            yield port
            return
        if state != "unused":
            server.listen()
        if state in ("listens", "shared", "everywhere"):
            yield port
            return
        if state != "unused":
            client = socket.create_connection(("127.0.0.1", port))
            server.accept()[0].close()  # who closes first keeps the port
            assert client.recv(1) == b""
            if state == "half closed":
                server.close()
                yield port
                client.close()
                return
            client.close()
    yield port


@posix
@pytest.mark.parametrize(
    ("state", "used"),
    [
        ("unused", False),
        ("half closed", False),
        ("closed", False),
        ("bound", True),
        ("strict", True),
        ("listens", True),
        ("shared", True),
        ("everywhere", True),
    ],
)
def test_up_refuses_a_port_in_use(
    rehearse: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    state: str,
    used: bool,
) -> None:
    """A hub left from an earlier run must not answer for the new one."""
    monkeypatch.setattr(rehearse, "PROXY_PORTS", ())
    with _port(state) as port:
        monkeypatch.setattr(rehearse, "HUBS", (("hub_latest/a", "latest", port),))
        if used:
            with pytest.raises(SystemExit, match=f"in use: port {port}"):
                rehearse.refuse_ports_in_use(tmp_path)
        else:
            rehearse.refuse_ports_in_use(tmp_path)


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
@pytest.mark.parametrize("when", ["before", "during"])
def test_a_signal_ends_a_wait_whose_condition_is_true(
    rehearse: ModuleType, default_signals: None, when: str
) -> None:
    pause = rehearse.stop_on_signals()

    def condition() -> bool:
        if when == "during":
            signal.raise_signal(signal.SIGINT)
        return True

    rehearse.wait_until(lambda: True, "nothing", pause)
    if when == "before":
        signal.raise_signal(signal.SIGINT)
    with pytest.raises(rehearse.Stopped):
        rehearse.wait_until(condition, "nothing", pause)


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
        self.env: dict[str, str] = {}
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

    def popen(self, argv: list[str], **options: Any) -> FakeProcess:
        name = self.names.get(argv[-1], "haproxy")
        self.started.append(process := FakeProcess(name, 1000 + len(self.started)))
        process.env = options["env"]
        if name == "haproxy":
            process.polls_left = 3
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
def test_only_the_hubs_get_the_database(
    rehearse: ModuleType, default_signals: None, machine: Machine, tmp_path: Path
) -> None:
    with pytest.raises(SystemExit, match="HAProxy exited"):
        rehearse.up(tmp_path)
    given = {process.name: rehearse.DATABASE_URL_ENV in process.env for process in machine.started}
    assert given == {name: name != "haproxy" for name in PROCESSES}


@posix
def test_one_up_at_a_time(
    rehearse: ModuleType,
    default_signals: None,
    machine: Machine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first holds the directory from before the port probe until all processes ended."""
    steps: dict[str, bool] = {}

    def second(step: str) -> None:
        files = {file: file.read_text() for file in tmp_path.glob("*.pid")}
        started = len(machine.started)
        with pytest.raises(SystemExit, match="Another `up` runs"):
            rehearse.up(tmp_path)
        assert {file: file.read_text() for file in tmp_path.glob("*.pid")} == files
        assert len(machine.started) == started
        steps[step] = True

    terminate = FakeProcess.terminate

    def terminated(process: FakeProcess) -> None:
        second("cleanup")
        terminate(process)

    monkeypatch.setattr(rehearse, "refuse_ports_in_use", lambda _run_dir: second("probe"))
    monkeypatch.setattr(FakeProcess, "terminate", terminated)
    machine.at_start = lambda _process: second("start")
    with pytest.raises(SystemExit, match="HAProxy exited"):
        rehearse.up(tmp_path)
    assert list(steps) == ["probe", "start", "cleanup"]
    assert _is_free(rehearse, tmp_path, rehearse.UP_LOCK)


@posix
def test_a_process_that_we_start_does_not_get_the_lock(
    rehearse: ModuleType, tmp_path: Path
) -> None:
    with rehearse.locked(tmp_path / "lock") as held:
        assert held
        child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        assert _is_free(rehearse, tmp_path, "lock")
    finally:
        child.communicate(b"\n")


@posix
def test_pid_files_of_a_killed_up_go_when_the_ports_are_free(
    rehearse: ModuleType,
    default_signals: None,
    machine: Machine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    left = tmp_path / "hub_latest_a.pid"
    left.write_text("99")

    def refuse(_run_dir: Path) -> None:
        raise SystemExit("in use")

    with monkeypatch.context() as patch:
        patch.setattr(rehearse, "refuse_ports_in_use", refuse)
        with pytest.raises(SystemExit, match="in use"):
            rehearse.up(tmp_path)
    assert left.exists()  # the message names it
    machine.at_start = lambda _process: signal.raise_signal(signal.SIGINT)
    monkeypatch.setattr(
        rehearse, "published_releases", lambda _run_dir: {} if left.exists() else RELEASES
    )
    rehearse.up(tmp_path)


@posix
@pytest.mark.parametrize("suspended", [False, True])
def test_up_notices_an_exit_only_under_the_lock(
    rehearse: ModuleType,
    default_signals: None,
    machine: Machine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    suspended: bool,
) -> None:
    """From then on the system can give the process id to another process.

    A `check` that is suspended while it holds the lock keeps `up` from that, but not from
    its end.
    """
    monkeypatch.setattr(rehearse, "LOCK_SECS", 0.05)
    noticed: list[bool] = []

    def watched(name: str) -> None:
        method = getattr(FakeProcess, name)

        def watch(process: FakeProcess, *args: Any, **options: Any) -> Any:
            noticed.append(not _is_free(rehearse, tmp_path, rehearse.PIDS_LOCK))
            return method(process, *args, **options)

        monkeypatch.setattr(FakeProcess, name, watch)

    for name in ("poll", "terminate", "wait"):
        watched(name)
    with contextlib.ExitStack() as check:

        def suspend(process: FakeProcess) -> None:
            if process.name == "haproxy" and suspended:
                machine.started[0].returncode = -9  # nobody may see this while starting
                check.enter_context(rehearse.locked(tmp_path / rehearse.PIDS_LOCK))
                threading.Timer(0.3, signal.raise_signal, [signal.SIGINT]).start()

        machine.at_start = suspend
        if suspended:
            rehearse.up(tmp_path)
        else:
            with pytest.raises(SystemExit, match="HAProxy exited"):
                rehearse.up(tmp_path)
    assert noticed and all(noticed)
    monkeypatch.undo()
    _assert_clean(machine, tmp_path)


@posix
def test_cleanup_needs_no_run_directory(
    rehearse: ModuleType, default_signals: None, machine: Machine, tmp_path: Path
) -> None:
    def delete(process: FakeProcess) -> None:
        if process.name == "haproxy":
            shutil.rmtree(tmp_path / "run")
            signal.raise_signal(signal.SIGINT)

    machine.at_start = delete
    rehearse.up(tmp_path / "run")
    _assert_clean(machine, tmp_path / "run")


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
    """Even if the pid file of one hub cannot be written, another hub cannot be told to
    stop, and a signal comes each time that a process is told."""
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


@posix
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


class Proxy:
    """Hubs behind a proxy. All but 1.18 serve the same release, so their answers are equal."""

    def __init__(self, rehearse: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rehearse = rehearse
        self.counts = dict.fromkeys((name for name, _, _ in rehearse.HUBS), 0)
        self.version = {f"http://127.0.0.1:{port}/mcp": name for _, name, port in rehearse.HUBS} | {
            rehearse.FRONT + route: name for route, name in rehearse.ROUTES.items()
        }
        self.leads_to = {
            rehearse.FRONT + route: [name for name, of, _ in rehearse.HUBS if of == version]
            for route, version in rehearse.ROUTES.items()
        }
        self.asked: list[str] = []
        for name in ("call", "servers"):
            monkeypatch.setattr(rehearse, name, getattr(self, name))

    def servers(self, _client: object) -> dict[str, dict[str, str]]:
        return {name: {"stot": str(count)} for name, count in self.counts.items()}

    def call(self, _client: object, url: str, tool: str, _arguments: object) -> dict[str, Any]:
        for hub in self.leads_to.get(url, [])[:1]:
            self.counts[hub] += 1
        if tool == "search_api":
            return {"hits": [] if "1.18" in url else [self.rehearse.NEW_IN_1_19]}
        self.asked.append(url)
        release, ahead = RELEASES[self.version[url]]
        return {
            "indexed_framework_version": f"v{release}",
            "indexed_framework_commits_ahead": ahead,
        }

    def check_routes(self) -> None:
        answer = SimpleNamespace(status_code=404)
        client = SimpleNamespace(post=lambda *_args, **_options: answer)
        self.rehearse.check_routes(client, RELEASES)


def test_check_asks_every_hub_and_every_address(
    rehearse: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy = Proxy(rehearse, monkeypatch)
    proxy.check_routes()
    asked = proxy.asked
    assert len(asked) == len(set(asked)) == len(rehearse.HUBS) + len(rehearse.ROUTES)


@pytest.mark.parametrize("route", _map())
@pytest.mark.parametrize(
    "hub", ["hub_latest/a", "hub_latest/b", "hub_head/a", "hub_1_19/a", "hub_1_18/a", None]
)
def test_an_address_must_reach_its_own_backend(
    rehearse: ModuleType, monkeypatch: pytest.MonkeyPatch, route: str, hub: str | None
) -> None:
    """Also if the answers don't show it. None: no hub got the request."""
    proxy = Proxy(rehearse, monkeypatch)
    proxy.leads_to[rehearse.FRONT + route] = [hub] if hub else []
    if hub and hub.startswith(_map()[route] + "/"):
        proxy.check_routes()
    else:
        with pytest.raises(RuntimeError, match=f"{route} reached"):
            proxy.check_routes()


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
        self.pid = 100
        self.drained = False
        #: Waits before a stopped hub is back.
        self.waits_until_back = 0
        self.killed: list[int] = []
        self.calls = {"hub_latest/a": 0, "hub_latest/b": 0}
        self.errors: list[Exception] = []
        self.patience = 10.0
        self.exits_in_drain = self.idle_after_return = self.never_idle = False
        self.b_waits_for_a = self.drain_does_nothing = False
        self.stop_at = ""
        self.stopped = False
        self.start()

    @property
    def status(self) -> str:
        if self.waits_until_back:
            return "DOWN"
        return "DRAIN" if self.drained else "UP"

    def start(self) -> None:
        self.pid += 1
        self.rehearse.pid_file(self.run_dir, "hub_latest/a").write_text(str(self.pid))

    def set_state(self, _run_dir: Path, _hub: str, state: str) -> None:
        self.drained = state == "drain"
        if self.drained and self.exits_in_drain:
            self.start()

    def kill(self, pid: int, _sig: int) -> None:
        assert not _is_free(self.rehearse, self.run_dir, self.rehearse.PIDS_LOCK)
        self.killed.append(pid)
        if pid != self.pid:
            raise ProcessLookupError
        self.waits_until_back = 20

    def servers(self, _client: object) -> dict[str, dict[str, str]]:
        self.stopped |= self.stop_at == "idle" and self.drained
        status = self.status
        busy = "1" if self.never_idle else "0"
        return {
            name: {"status": status, "scur": busy, "stot": str(count)}
            for name, count in self.calls.items()
        }

    def call(self, *_call: object) -> None:
        time.sleep(0.001)
        if self.errors:
            raise self.errors.pop()
        idle = self.killed and self.idle_after_return
        if not idle and (self.status == "UP" or self.drain_does_nothing):
            self.calls["hub_latest/a"] += 1
        while self.b_waits_for_a and self.status != "UP":
            time.sleep(0.001)
        self.calls["hub_latest/b"] += 1

    def pause(self, _secs: float) -> None:
        if self.stopped:
            raise self.rehearse.Stopped("Stopped by a signal.")
        if self.waits_until_back:
            self.waits_until_back -= 1
            if not self.waits_until_back:
                self.start()
        time.sleep(0.001)


@pytest.fixture
def setup(rehearse: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Setup]:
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
    monkeypatch.setattr(rehearse, "LOCK_SECS", 0.05)
    with rehearse.locked(tmp_path / rehearse.UP_LOCK):
        yield setup


def _lose_a_hub(setup: Setup, *, planned: bool) -> None:
    setup.rehearse.check_losing_a_hub(None, setup.run_dir, setup.pause, planned=planned)


@pytest.mark.parametrize("planned", [True, False])
def test_losing_a_hub_passes(setup: Setup, planned: bool) -> None:
    _lose_a_hub(setup, planned=planned)
    assert setup.killed == [101]


def test_check_stops_the_hub_that_runs_after_the_drain(setup: Setup) -> None:
    setup.exits_in_drain = True
    _lose_a_hub(setup, planned=True)
    assert setup.killed == [102]


@pytest.mark.parametrize("planned", [True, False])
def test_the_other_hub_must_answer_while_the_first_is_away(setup: Setup, planned: bool) -> None:
    """Not only once the first is back."""
    setup.b_waits_for_a, setup.patience = True, 0.5
    with pytest.raises(SystemExit, match="hub_latest/b to answer"):
        _lose_a_hub(setup, planned=planned)
    assert setup.status == "UP"


@pytest.mark.parametrize("planned", [True, False])
def test_the_first_hub_may_get_no_search_while_it_is_out(setup: Setup, planned: bool) -> None:
    setup.drain_does_nothing = True
    with pytest.raises(RuntimeError, match="hub_latest/a got searches while it was out"):
        _lose_a_hub(setup, planned=planned)


@pytest.mark.parametrize("stop_at", ["idle", "pid"])
def test_no_hub_is_stopped_after_a_stop_request(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, stop_at: str
) -> None:
    """The request comes with the answer that ends the wait, or just before the signal."""
    setup.stop_at = stop_at
    running_pid = setup.rehearse.running_pid

    def interrupted(run_dir: Path, hub: str) -> Any:
        setup.stopped = True
        return running_pid(run_dir, hub)

    if stop_at == "pid":
        monkeypatch.setattr(setup.rehearse, "running_pid", interrupted)
    with pytest.raises(setup.rehearse.Stopped):
        _lose_a_hub(setup, planned=True)
    assert setup.killed == []
    assert setup.status == "UP"


@pytest.mark.parametrize("fails", [1, 2, 4])
def test_the_searches_end_if_one_cannot_start(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, fails: int
) -> None:
    started: list[threading.Thread] = []
    start = threading.Thread.start

    def start_some(thread: threading.Thread) -> None:
        if len(started) == fails - 1:
            raise RuntimeError("can't start new thread")
        thread.daemon = True  # so that a failure of this test ends
        start(thread)
        started.append(thread)

    monkeypatch.setattr(threading.Thread, "start", start_some)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        _lose_a_hub(setup, planned=True)
    assert [thread.is_alive() for thread in started] == [False] * (fails - 1)


@pytest.mark.parametrize("busy", [True, False])
@pytest.mark.parametrize("up_runs", [True, False])
@pytest.mark.parametrize("content", ["101", "99", "1", "0", "-1", None])
def test_check_signals_only_a_hub_that_up_has(
    rehearse: ModuleType,
    setup: Setup,
    tmp_path: Path,
    content: str | None,
    up_runs: bool,
    busy: bool,
) -> None:
    """*busy*: `up` is changing the pid files. 99: the hub exited, and `up` has yet to see it."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    if content is not None:
        rehearse.pid_file(run_dir, "hub_latest/a").write_text(content)
    setup.run_dir = run_dir
    with contextlib.ExitStack() as others:
        for name, taken in ((rehearse.UP_LOCK, up_runs), (rehearse.PIDS_LOCK, busy)):
            if taken:
                others.enter_context(rehearse.locked(run_dir / name))
        if content == "101" and up_runs and not busy:
            assert rehearse.signal_hub(run_dir, "hub_latest/a", 15, setup.pause) == 101
        else:
            with pytest.raises(RuntimeError, match="is not running|is not a hub"):
                rehearse.signal_hub(run_dir, "hub_latest/a", 15, setup.pause)
    assert setup.killed == (
        [int(content)] if content in ("101", "99") and up_runs and not busy else []
    )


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
    with pytest.raises(RuntimeError, match="failed searches: .+: 1}"):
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
