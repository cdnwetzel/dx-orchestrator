"""Tests for the manifest ``runner:`` block and runner_manager lifecycle.

Hermetic: the "llama-server" is a fixture script that binds a port and answers
/health. State is redirected to tmp_path via DX_STATE_DIR and the manifest via
DX_CONFIG (monkeypatched, never leaked to other tests).
"""

from __future__ import annotations

import json
import socket
import time
from pathlib import Path

import pytest

from dx.config_loader import ConfigError, RunnerSpec, get_route_for_role
from dx.runner_manager import (
    RunnerError,
    RunnerState,
    ensure_runner,
    runner_status,
    stop_runner,
)

FAKE_SERVER = Path(__file__).parent / "fixtures" / "runners" / "fake_llama_server.py"


def _use_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runner_block: str) -> None:
    manifest = tmp_path / "manifest.yml"
    manifest.write_text(
        "roles:\n"
        "  default:\n"
        "    endpoint: http://localhost:11434\n"
        "  backend-engineer:\n"
        "    endpoint: http://weasel:11434\n"
        "    model: qwen3-coder:30b\n"
        f"{runner_block}",
        encoding="utf-8",
    )
    monkeypatch.setenv("DX_CONFIG", str(manifest))


def _use_state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DX_STATE_DIR", str(tmp_path / "dx-state"))


GOOD = (
    "    runner:\n"
    "      type: llama-server\n"
    f"      binary: {FAKE_SERVER}\n"
    "      port: 5199\n"
    "      startup_s: 30\n"
)


def test_runner_parses_into_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_manifest(tmp_path, monkeypatch, GOOD)
    route = get_route_for_role("backend-engineer")
    assert route.runner is not None
    assert route.runner.port == 5199
    assert route.runner.binary == str(FAKE_SERVER)
    assert route.runner.endpoint == "http://127.0.0.1:5199"


def test_role_without_runner_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_manifest(tmp_path, monkeypatch, "")
    route = get_route_for_role("backend-engineer")
    assert route.runner is None
    assert route.endpoint == "http://weasel:11434"


@pytest.mark.parametrize(
    "block,needle",
    [
        ("    runner: 7\n", "must be a mapping"),
        ("    runner:\n      type: whisper\n", "not supported"),
        ("    runner:\n      port: 5199\n", "binary is required"),
        ("    runner:\n      binary: /x\n      port: abc\n", "must be an integer"),
        ("    runner:\n      binary: /x\n      port: 80\n", "outside 1024-65535"),
        ("    runner:\n      binary: /x\n      port: 5199\n      args: [--port, \"1\"]\n", "owns"),
        ("    runner:\n      binary: /x\n      port: 5199\n      env: {A: [1]}\n", "must be strings"),
        ("    runner:\n      binary: /x\n      port: 5199\n      startup_s: -5\n", "startup_s"),
    ],
)
def test_runner_config_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, block: str, needle: str
) -> None:
    _use_manifest(tmp_path, monkeypatch, block)
    with pytest.raises(ConfigError) as exc:
        get_route_for_role("backend-engineer")
    assert needle in str(exc.value)


def _spec() -> RunnerSpec:
    return RunnerSpec(binary=str(FAKE_SERVER), args=(), env={}, port=5199, startup_s=30)


def test_ensure_start_reuse_and_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_state_dir(tmp_path, monkeypatch)
    try:
        endpoint = ensure_runner("backend-engineer", _spec())
        assert endpoint == "http://127.0.0.1:5199"
        state = json.loads(RunnerState.path("backend-engineer").read_text())
        first_pid = state["pid"]
        assert state["port"] == 5199

        # Second ensure reuses the live process rather than stacking another.
        assert ensure_runner("backend-engineer", _spec()) == endpoint
        state2 = json.loads(RunnerState.path("backend-engineer").read_text())
        assert state2["pid"] == first_pid

        status = runner_status("backend-engineer")
        assert "healthy" in status and str(first_pid) in status
    finally:
        stopped = stop_runner("backend-engineer")
    assert stopped
    assert not RunnerState.path("backend-engineer").exists()


def test_refuses_foreign_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_state_dir(tmp_path, monkeypatch)
    squatter = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    squatter.bind(("127.0.0.1", 5199))
    squatter.listen(1)
    try:
        with pytest.raises(RunnerError) as exc:
            ensure_runner("backend-engineer", _spec())
        assert "already in use" in str(exc.value)
    finally:
        squatter.close()


def test_missing_binary_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_state_dir(tmp_path, monkeypatch)
    spec = RunnerSpec(binary="/no/such/llama-server", args=(), env={}, port=5199)
    with pytest.raises(RunnerError) as exc:
        ensure_runner("backend-engineer", spec)
    assert "does not exist" in str(exc.value)


def test_stale_state_with_live_foreign_port_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_state_dir(tmp_path, monkeypatch)
    # State file names a dead pid while a stranger holds the port: dx must
    # not assume ownership and kill it.
    RunnerState.path("backend-engineer").parent.mkdir(parents=True, exist_ok=True)
    RunnerState.path("backend-engineer").write_text(
        json.dumps(
            {"pid": 4194321, "port": 5199, "binary": "x", "started_at": time.time()}
        ),
        encoding="utf-8",
    )
    squatter = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    squatter.bind(("127.0.0.1", 5199))
    squatter.listen(1)
    try:
        with pytest.raises(RunnerError) as exc:
            ensure_runner("backend-engineer", _spec())
        assert "does not own" in str(exc.value)
    finally:
        squatter.close()
