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


@pytest.fixture(autouse=True)
def here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The working directory of each test, because the script changes it."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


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


def _is_up(body: str) -> bool:
    """What HAProxy makes of this answer to its health check."""
    patterns = re.findall(r"^    http-check expect rstring '(.*)'$", CONFIG, flags=re.M)
    assert len(patterns) == CONFIG.count("http-check expect") == 2
    return all(re.search(pattern, body) for pattern in patterns)


@pytest.mark.parametrize(
    ("body", "up"),
    [
        ('{"jsonrpc":"2.0","id":1,"result":{}}', True),
        ('{"result": {}, "id": 1, "jsonrpc": "2.0"}', True),
        ('{ "result" : {}, "jsonrpc" : "2.0", "id" : 1 }', True),
        ('{"jsonrpc":"2.0","id":1,"error":{"code":-32601,"message":"no"}}', False),
        ('{"jsonrpc":"2.0","id":12,"result":{}}', False),
        ('{"jsonrpc":"2.0","id":"1","result":{}}', False),
        ('{"jsonrpc":"2.0","id":null,"result":{}}', False),
        ('{"jsonrpc":"2.0","id":1,"method":"ping"}', False),  # a server that echoes
        ("<html>It works: result 1</html>", False),
        ("{}", False),
        ("", False),
    ],
)
def test_only_an_answer_to_the_ping_is_healthy(body: str, up: bool) -> None:
    assert _is_up(body) == up


async def test_the_real_hub_is_healthy() -> None:
    """Both sides of the health check: our request, and what a hub makes of it."""
    from pipecat_context_hub.server.http_transport import bind
    from pipecat_context_hub.server.main import create_server

    (check,) = re.findall(r"^    http-check send (.*)$", CONFIG, flags=re.M)
    headers = dict(re.findall(r'hdr (\S+) ("[^"]*"|\S+)', check))
    (body,) = re.findall(r'body "(.*)"$', check)
    server = create_server(
        SimpleNamespace(),  # a ping reads no index
        configured_repos=set(),
        tainted_repos=set(),
    )
    with contextlib.closing(bind("127.0.0.1", 0, [])) as binding:
        security = binding.security
    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=security,
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000"
        ) as client,
    ):
        answer = await client.post(
            "/mcp",
            headers={name: value.strip('"') for name, value in headers.items()},
            content=body.replace('\\"', '"'),
        )
    assert _is_up(answer.text), answer.text


def test_a_slow_ping_is_no_failure() -> None:
    """Without `timeout check`, HAProxy gives a hub only `inter` for its answer."""
    (interval,) = re.findall(r"default-server check inter (\d+)s", CONFIG)
    (patience,) = re.findall(r"^    timeout check (\d+)s$", CONFIG, flags=re.M)
    assert int(patience) >= 3 * int(interval)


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
        thread.join(10)
    # Nobody makes a client in another way.
    assert (REHEARSAL / "rehearse.py").read_text(encoding="utf-8").count("httpx.Client(") == 1


# -- up ------------------------------------------------------------------------

posix = pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="POSIX signals")
SIGNALS = ("SIGINT", "SIGTERM", "SIGHUP")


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
    here: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    mode: int,
    mine: bool,
    safe: bool,
) -> None:
    def next_step() -> None:
        raise InterruptedError

    uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: uid if mine else uid + 1)
    monkeypatch.setattr(shutil, "which", lambda _name: "haproxy")
    monkeypatch.setattr(rehearse, "up_lock", next_step)
    here.chmod(mode)
    with pytest.raises(InterruptedError if safe else SystemExit, match=None if safe else "chmod"):
        getattr(rehearse, command)(here)
    assert list(here.iterdir()) == []


@posix
@pytest.mark.parametrize("umask", [0o002, 0o000, 0o022])
def test_up_makes_a_private_run_directory(
    rehearse: ModuleType, default_signals: None, machine: Machine, here: Path, umask: int
) -> None:
    machine.at_start = lambda _process: signal.raise_signal(signal.SIGINT)
    before = os.umask(umask)
    try:
        rehearse.up(here / "run")
    finally:
        os.umask(before)
    assert (here / "run").stat().st_mode & 0o777 == 0o700


@posix
def test_a_directory_put_in_place_of_ours_is_not_used(
    rehearse: ModuleType, default_signals: None, machine: Machine, here: Path
) -> None:
    """Whoever can write to the parent can do that. So we use no file by its full path."""
    run_dir = here / "run"

    def replace(process: FakeProcess) -> None:
        if process is machine.started[0]:
            run_dir.rename(here / "ours")
            run_dir.mkdir()

    machine.at_start = replace
    with pytest.raises(SystemExit, match="HAProxy exited"):
        rehearse.up(run_dir)
    assert list(run_dir.iterdir()) == []
    assert len(list((here / "ours").glob("*.log"))) == len(rehearse.HUBS)
    for process in machine.started:
        assert str(run_dir) not in str(process.options)


@posix
def test_a_hub_gets_no_setting_from_a_file(
    rehearse: ModuleType, default_signals: None, machine: Machine, here: Path
) -> None:
    """It looks for a .env in its working directory. Only root can write to /."""
    with pytest.raises(SystemExit, match="HAProxy exited"):
        rehearse.up(here)
    for process in machine.started[:-1]:
        assert str(process.options["cwd"]) == "/"
        for name in ("PIPECAT_HUB_CONFIG_FILE", "PIPECAT_HUB_DATA_DIR"):
            path = Path(process.options["env"][name])
            assert path.parent == Path("/") and not path.exists()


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
    state: str,
    used: bool,
) -> None:
    """A hub left from an earlier run must not answer for the new one."""
    monkeypatch.setattr(rehearse, "PROXY_PORTS", ())
    with _port(state) as port:
        monkeypatch.setattr(rehearse, "HUBS", (("hub_latest/a", "latest", port),))
        if used:
            with pytest.raises(SystemExit, match=f"in use: port {port}"):
                rehearse.refuse_ports_in_use()
        else:
            rehearse.refuse_ports_in_use()


@posix
def test_the_message_finds_what_a_killed_up_left(
    rehearse: ModuleType,
    default_signals: None,
    machine: Machine,
    here: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(SystemExit, match="HAProxy exited"):
        rehearse.up(here)
    monkeypatch.undo()
    monkeypatch.setattr(rehearse, "in_use", lambda _port: True)
    with pytest.raises(SystemExit) as refusal:
        rehearse.refuse_ports_in_use()
    (pattern,) = re.findall(r"grep -E '(.*)'", str(refusal.value))
    for process in machine.started:
        assert re.search(pattern, " ".join(process.argv))
    assert not re.search(pattern, "pipecat-context-hub serve --transport http --port 9024")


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

    def __init__(self, name: str, argv: list[str], options: dict[str, Any]) -> None:
        self.name, self.argv, self.options = name, argv, options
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
        self.returncode = self.returncode or -9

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
        self.started.append(process := FakeProcess(name, argv, options))
        if name == "haproxy":
            process.polls_left = 2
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
    monkeypatch.setattr(rehearse, "refuse_ports_in_use", lambda: None)
    monkeypatch.setattr(rehearse, "published_releases", lambda: RELEASES)
    monkeypatch.setattr(rehearse, "call", status)
    monkeypatch.setattr(rehearse, "servers", lambda _client: {"any": {"status": "UP"}})
    monkeypatch.setattr(rehearse.wait_until, "__defaults__", (2.0,))
    return machine


PROCESSES = ("hub_latest/a", "hub_latest/b", "hub_head/a", "hub_1_19/a", "hub_1_18/a", "haproxy")


def _assert_clean(machine: Machine) -> None:
    assert [process.name for process in machine.started if process.poll() is None] == []


@posix
def test_only_the_hubs_get_the_database(
    rehearse: ModuleType, default_signals: None, machine: Machine, here: Path
) -> None:
    with pytest.raises(SystemExit, match="HAProxy exited"):
        rehearse.up(here)
    given = {
        process.name: rehearse.DATABASE_URL_ENV in process.options["env"]
        for process in machine.started
    }
    assert given == {name: name != "haproxy" for name in PROCESSES}


@posix
def test_one_up_at_a_time(
    rehearse: ModuleType,
    default_signals: None,
    machine: Machine,
    here: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first holds the directory from before the port probe until all processes ended."""
    steps: dict[str, bool] = {}
    request = here / "hub_latest_a.stop"

    def second(step: str) -> None:
        request.touch()
        started = len(machine.started)
        with pytest.raises(SystemExit, match="Another `up` runs"):
            rehearse.up(here)
        assert len(machine.started) == started
        request.unlink()  # it is for the first
        steps[step] = True

    terminate = FakeProcess.terminate

    def terminated(process: FakeProcess) -> None:
        second("cleanup")
        terminate(process)

    monkeypatch.setattr(rehearse, "refuse_ports_in_use", lambda: second("probe"))
    monkeypatch.setattr(FakeProcess, "terminate", terminated)
    machine.at_start = lambda _process: second("start")
    with pytest.raises(SystemExit, match="HAProxy exited"):
        rehearse.up(here)
    assert list(steps) == ["probe", "start", "cleanup"]
    with rehearse.up_lock() as held:
        assert held


@posix
def test_a_process_that_we_start_does_not_get_the_lock(rehearse: ModuleType) -> None:
    with rehearse.up_lock() as held:
        assert held
        child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        with rehearse.up_lock() as held:
            assert held
    finally:
        child.communicate(b"\n", timeout=30)


@posix
def test_up_drops_the_requests_of_an_earlier_check(
    rehearse: ModuleType,
    default_signals: None,
    machine: Machine,
    here: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    requests = [
        here / f"{name.replace('/', '_')}.{word}"
        for name, _, _ in rehearse.HUBS
        for word in ("stop", "kill")
    ]
    for request in requests:
        request.touch()
    with pytest.raises(SystemExit, match="HAProxy exited"):
        rehearse.up(here)
    assert not any(request.exists() for request in requests)
    assert "exited (" not in capsys.readouterr().out


@posix
@pytest.mark.parametrize("during", PROCESSES)
def test_a_signal_while_a_process_starts_leaves_nothing_running(
    rehearse: ModuleType, default_signals: None, machine: Machine, here: Path, during: str
) -> None:
    def interrupt(process: FakeProcess) -> None:
        if process.name == during:
            signal.raise_signal(signal.SIGINT)
            signal.raise_signal(signal.SIGHUP)

    machine.at_start = interrupt
    rehearse.up(here)
    assert during in [process.name for process in machine.started]
    _assert_clean(machine)


@posix
@pytest.mark.parametrize("name", PROCESSES)
def test_a_process_that_exits_at_once_ends_up_at_once(
    rehearse: ModuleType,
    default_signals: None,
    machine: Machine,
    here: Path,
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
        rehearse.up(here)
    _assert_clean(machine)


@posix
@pytest.mark.parametrize("fault", ["log", "request", "directory"])
def test_cleanup_reaches_every_process(
    rehearse: ModuleType,
    default_signals: None,
    machine: Machine,
    here: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    """`up` stops all its processes and shows the first error, whatever file is unusable."""
    run_dir = here / "run"
    terminate = FakeProcess.terminate

    def interrupted(process: FakeProcess) -> None:
        signal.raise_signal(signal.SIGINT)
        terminate(process)

    def at_start(process: FakeProcess) -> None:
        process.stubborn = len(machine.started) == 1
        if fault == "log":
            (run_dir / "hub_head_a.log").mkdir(exist_ok=True)
        elif process.name == "haproxy" and fault == "request":
            (run_dir / "hub_head_a.stop").mkdir()
        elif process.name == "haproxy":
            shutil.rmtree(run_dir)

    monkeypatch.setattr(FakeProcess, "terminate", interrupted)
    machine.at_start = at_start
    shown = (
        "HAProxy exited"
        if fault == "directory"
        else f"hub_head_a.{fault.replace('request', 'stop')}"
    )
    with pytest.raises((OSError, SystemExit), match=shown):
        rehearse.up(run_dir)
    assert len(machine.started) == (2 if fault == "log" else 6)
    _assert_clean(machine)


@posix
def test_up_refuses_a_hub_that_answers_for_another_version(
    rehearse: ModuleType,
    default_signals: None,
    machine: Machine,
    here: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status = rehearse.call

    def second_latest_is_old(client: object, url: str, *call: object) -> Any:
        answer = status(client, url, *call)
        return answer | ({"indexed_framework_version": "v1.18.0"} if ":8122/" in url else {})

    monkeypatch.setattr(rehearse, "call", second_latest_is_old)
    with pytest.raises(SystemExit, match=r":8122/mcp answers from \('1.18.0', 0\)"):
        rehearse.up(here)
    _assert_clean(machine)


@posix
def test_each_hub_starts_again_after_the_delay(
    rehearse: ModuleType, machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One is independent of the other."""
    clock = 0.0
    monkeypatch.setattr(rehearse, "time", SimpleNamespace(monotonic=lambda: clock))
    processes = _running(rehearse)
    a, b = "hub_latest/a", "hub_latest/b"
    exits = {0.5: a, 2.0: b}
    back: dict[str, float] = {}

    def pause(secs: float) -> None:
        nonlocal clock
        for process in machine.started[len(rehearse.HUBS) :]:
            back.setdefault(process.name, clock)
        clock += secs
        if clock in exits:
            processes[exits[clock]].returncode = -9
        if clock > 10:
            processes["haproxy"].returncode = 1

    with pytest.raises(SystemExit, match="HAProxy exited"):
        rehearse.supervise(processes, pause)
    assert back == {a: 0.5 + rehearse.RESTART_SECS, b: 2.0 + rehearse.RESTART_SECS}


def _running(rehearse: ModuleType) -> dict[str, Any]:
    processes: dict[str, Any] = {}
    for hub in rehearse.HUBS:
        rehearse.start_hub(processes, *hub)
    return processes | {"haproxy": FakeProcess("haproxy", [], {})}


@posix
@pytest.mark.parametrize("runs", [True, False])
@pytest.mark.parametrize("hub", ["hub_latest/a", "hub_head/a", "hub_nope/a", "haproxy"])
@pytest.mark.parametrize(("word", "code"), [("stop", -15), ("kill", -9), ("restart", None)])
def test_up_signals_the_hub_of_a_request_once(
    rehearse: ModuleType, machine: Machine, hub: str, word: str, code: int | None, runs: bool
) -> None:
    """Nothing happens for an unknown hub or word, or if the hub has exited already."""
    processes = _running(rehearse)
    known = hub in processes and hub != "haproxy" and code is not None
    if hub in processes and not runs and hub != "haproxy":
        processes[hub].returncode = 7
    expected = {name: process.returncode for name, process in processes.items()}
    if known and runs:
        expected[hub] = code
    request = rehearse.hub_file(hub, word)
    request.touch()
    ticks = 0

    def pause(_secs: float) -> None:
        nonlocal ticks
        ticks += 1
        assert {name: process.returncode for name, process in processes.items()} == expected
        assert request.exists() != known
        if ticks == 3:
            raise rehearse.Stopped

    with pytest.raises(rehearse.Stopped):
        rehearse.supervise(processes, pause)
    assert len(machine.started) == len(rehearse.HUBS)


# -- check ---------------------------------------------------------------------


@pytest.mark.parametrize("ahead", [0, 5])
def test_the_versions_come_from_the_database(
    rehearse: ModuleType, monkeypatch: pytest.MonkeyPatch, ahead: int
) -> None:
    listed = {
        "latest": "1.19",
        "versions": {
            "1.19": {"pipecat_version": "1.19.0", "build": "x"},
            "1.20": {"pipecat_version": "1.20.0", "build": None},
            "head": {"pipecat_version": "1.19.0", "build": "y", "commits_ahead": ahead},
        },
    }
    options: dict[str, Any] = {}

    def run(_argv: list[str], **given: Any) -> SimpleNamespace:
        options.update(given)
        return SimpleNamespace(returncode=0, stdout=json.dumps(listed))

    monkeypatch.setenv(rehearse.DATABASE_URL_ENV, "postgresql://nowhere/none")
    monkeypatch.setattr(subprocess, "run", run)
    release = ("1.19.0", 0)
    assert rehearse.published_releases() == {
        "1.19": release,
        "latest": release,
        "head": ("1.19.0", ahead),
    }
    assert str(options["cwd"]) == os.sep  # as for a hub: no .env there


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

    def set_state(_hub: str, state: str) -> None:
        states.append(state)
        if state == "drain" and fails == "drain":
            raise error("first")  # HAProxy can have accepted it already
        if state == "ready" and fails == "both":
            raise OSError("second")

    monkeypatch.setattr(rehearse, "set_state", set_state)

    def use() -> None:
        with rehearse.drained("hub"):
            if fails in ("body", "both"):
                raise error("first")

    if fails == "nothing":
        use()
    else:
        with pytest.raises(error, match="first"):
            use()
    assert states == ["drain", "ready"]


class Setup:
    """A running setup: hub a of /latest can go away, `up` does what `check` requests, and
    time passes only in `pause`."""

    def __init__(self, rehearse: ModuleType) -> None:
        self.rehearse = rehearse
        self.clock = 0.0
        #: Guards the rest. The searches run in threads.
        self.lock = threading.Lock()
        self.drained = self.down = False
        self.back_at = 0.0
        self.times_down = 3
        #: What `up` took.
        self.requests: list[str] = []
        self.calls = {name: 0 for name, _, _ in rehearse.HUBS}
        self.finished = 0
        self.errors: list[Exception] = []
        self.outage = 4.0
        self.up_is_busy = self.b_is_mute = self.never_idle = False
        self.drain_does_nothing = self.idle_after_return = False
        #: While a is away, this hub ("": an unknown one) gets one search of so many.
        self.fallback: tuple[str, int] | None = None
        #: The look at HAProxy's figures, since the drain, with which a signal comes.
        self.stop_at = 0
        self.looks = 0
        self.stopped = False

    @property
    def status(self) -> str:
        if self.down:
            return "DOWN"
        return "DRAIN" if self.drained else "UP"

    def set_state(self, _hub: str, state: str) -> None:
        with self.lock:
            self.drained = state == "drain"

    def servers(self, _client: object) -> dict[str, dict[str, str]]:
        with self.lock:
            self.looks += self.drained
            self.stopped |= 0 < self.stop_at <= self.looks
            status = self.status
            return {
                name: {
                    "status": status,
                    "scur": "1" if self.never_idle else "0",
                    "stot": str(count),
                    "chkdown": str(self.times_down),
                }
                for name, count in self.calls.items()
            }

    def call(self, *_call: object) -> None:
        time.sleep(0.001)
        with self.lock:
            self.finished += 1
            if self.errors:
                raise self.errors.pop()
            away = self.status != "UP"
            idle = self.requests and self.idle_after_return
            if (not away and not idle) or (self.drained and self.drain_does_nothing):
                self.calls["hub_latest/a"] += 1
            if away and self.fallback and self.finished % self.fallback[1] == 0:
                if self.fallback[0]:
                    self.calls[self.fallback[0]] += 1
                return
            self.calls["hub_latest/b"] += 1
            if away and self.b_is_mute:
                raise httpx.ReadTimeout("no answer")

    def pause(self, secs: float) -> None:
        if self.stopped:
            raise self.rehearse.Stopped("Stopped by a signal.")
        if not secs:
            return
        self.clock += secs
        with self.lock:
            if self.down and self.clock >= self.back_at:
                self.down = False
            for word in () if self.up_is_busy else ("stop", "kill"):
                if self.rehearse.taken(self.rehearse.hub_file("hub_latest/a", word)):
                    self.requests.append(word)
                    self.times_down += 1
                    self.down = self.outage > 0
                    self.back_at = self.clock + self.outage
            enough = self.finished + 4
        # A slow machine makes this slower, and never changes the result.
        give_up = time.monotonic() + 20
        while self.finished < enough and time.monotonic() < give_up:
            time.sleep(0.0005)


@pytest.fixture
def setup(rehearse: ModuleType, monkeypatch: pytest.MonkeyPatch) -> Setup:
    setup = Setup(rehearse)
    for name in ("set_state", "servers", "call"):
        monkeypatch.setattr(rehearse, name, getattr(setup, name))
    monkeypatch.setattr(rehearse, "time", SimpleNamespace(monotonic=lambda: setup.clock))
    monkeypatch.setattr(rehearse.wait_until, "__defaults__", (30.0,))
    return setup


def _lose_a_hub(setup: Setup, *, planned: bool) -> None:
    """Whatever happens, hub a is in service afterwards, and no request is left."""
    try:
        setup.rehearse.check_losing_a_hub(None, setup.pause, planned=planned)
    finally:
        assert not setup.drained
        assert [*Path().glob("*.stop"), *Path().glob("*.kill")] == []


@pytest.mark.parametrize("planned", [True, False])
@pytest.mark.parametrize("outage", [4.0, 0.0])
def test_losing_a_hub_passes(setup: Setup, planned: bool, outage: float) -> None:
    """Also if the outage is over before `check` looks again, because it was suspended."""
    setup.outage = outage
    _lose_a_hub(setup, planned=planned)
    assert setup.requests == ["stop" if planned else "kill"]


@pytest.mark.parametrize("planned", [True, False])
@pytest.mark.parametrize(
    ("fault", "value", "message"),
    [
        ("up_is_busy", True, "hub_latest/a to go down"),
        ("b_is_mute", True, "hub_latest/b to answer"),
        ("fallback", ("hub_head/a", 2), "searches went to .*hub_head/a"),
        ("fallback", ("", 1), "hub_latest/b to answer"),
        ("drain_does_nothing", True, "searches went to .*hub_latest/a"),
        ("outage", 1000.0, "the hub to start again"),
        ("idle_after_return", True, "searches on both hubs"),
        ("never_idle", True, "its searches to end"),
    ],
)
def test_check_fails_if_the_setup_does(
    setup: Setup, planned: bool, fault: str, value: object, message: str
) -> None:
    setattr(setup, fault, value)
    with pytest.raises((RuntimeError, SystemExit), match=message):
        _lose_a_hub(setup, planned=planned)


@pytest.mark.parametrize("look", [1, 2, 3])
def test_no_hub_is_stopped_after_a_stop_request(setup: Setup, look: int) -> None:
    """The signal comes while the searches end, just before the request, or just after."""
    setup.stop_at = look
    with pytest.raises(setup.rehearse.Stopped):
        _lose_a_hub(setup, planned=True)
    assert setup.looks == look
    assert setup.requests == []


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


@posix
@pytest.mark.parametrize("runs", ["here", "elsewhere", "nowhere"])
def test_check_needs_the_up_of_its_run_directory(
    rehearse: ModuleType, here: Path, monkeypatch: pytest.MonkeyPatch, runs: str
) -> None:
    def next_step() -> None:
        raise InterruptedError

    monkeypatch.setattr(rehearse, "published_releases", next_step)
    (here / "other").mkdir()
    os.chdir(here if runs == "here" else here / "other")
    with rehearse.up_lock() if runs != "nowhere" else contextlib.nullcontext():
        with pytest.raises(
            InterruptedError if runs == "here" else SystemExit,
            match=None if runs == "here" else "No `up` runs",
        ):
            rehearse.check(here)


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
    """Also if it starts elsewhere, as under `up`."""
    result = subprocess.run(
        ["haproxy", "-c", "-f", str(REHEARSAL / "haproxy.cfg")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
