"""The local rehearsal's proxy settings agree with its script."""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import signal
import socket
import subprocess
from pathlib import Path
from types import ModuleType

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
    versions = {name.partition("/")[0]: version for name, version, _ in rehearse.HUBS}
    assert {path: versions[backend] for path, backend in _map().items()} == rehearse.ROUTES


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


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="POSIX signals")
def test_a_closed_terminal_stops_everything_and_only_once(rehearse: ModuleType) -> None:
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    before = {sig: signal.getsignal(sig) for sig in signals}
    try:
        for sig in signals:
            signal.signal(sig, signal.SIG_DFL)
        rehearse.stop_on_signals()
        with pytest.raises(KeyboardInterrupt):
            signal.raise_signal(signal.SIGHUP)
        for sig in signals:  # none of these may interrupt the cleanup
            signal.raise_signal(sig)
    finally:
        for sig, handler in before.items():
            signal.signal(sig, handler)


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
