"""The local rehearsal's proxy settings agree with its script."""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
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


@pytest.mark.skipif(shutil.which("haproxy") is None, reason="haproxy is not installed")
def test_haproxy_accepts_the_settings(tmp_path: Path) -> None:
    result = subprocess.run(
        ["haproxy", "-c", "-f", "haproxy.cfg"],
        cwd=REHEARSAL,
        env={**os.environ, "REHEARSAL_RUN_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
