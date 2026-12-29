"""Per-role dedicated inference processes (``runner:`` in the manifest).

dx spawns a llama-server for a role on demand, points pxx at the loopback
port it chose, and keeps enough state to reuse the process across runs and to
tear it down deterministically. Two rules are absolute:

* dx never kills a process it does not own. A port that is answering without
  a dx state file is a stranger's process, and the answer is an error, not a
  cleanup.
* The state file is written only after the server has passed a real health
  check (HTTP 200 on ``/health``), so a crashed spawn never masquerades as a
  live runner on the next run's reuse check.

The 2026-12-28 weasel bench is the reason this exists: the tuned MoE split
(``-ngl 46 --n-cpu-moe 48``) was worth +21% over ollama auto, but only as
explicit flags on a dedicated llama-server — exactly what this module manages.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import time
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

from .config_loader import RunnerSpec


class RunnerError(RuntimeError):
    """The runner could not be started, reused, or stopped."""


def _state_root() -> Path:
    """Resolved runner state dir.

    Read per call (not at import) so DX_STATE_DIR is a real test hook the way
    DX_CONFIG is for the manifest: a fixture points it at tmp_path and no test
    can touch the operator's ~/.local/state/dx.
    """
    return Path(os.environ.get("DX_STATE_DIR", "~/.local/state/dx")).expanduser() / "runners"


@dataclass
class RunnerState:
    pid: int
    port: int
    binary: str
    started_at: float

    @staticmethod
    def path(slug: str) -> Path:
        return _state_root() / f"{slug}.json"

    @staticmethod
    def log_path(slug: str) -> Path:
        return _state_root() / f"{slug}.log"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


def _port_accepting(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _healthy(port: int) -> bool:
    """llama-server answers /health 200 once the model is loaded.

    TCP-connect alone is not enough: the socket binds before weights finish
    mapping, and pointing pxx at a half-loaded server is the cold-load stall
    this module exists to make explicit.
    """
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/health", timeout=2.0
        ) as resp:
            return bool(resp.status == 200)
    except Exception:
        return False


def _read_state(slug: str) -> RunnerState | None:
    path = RunnerState.path(slug)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return RunnerState(
            pid=int(data["pid"]),
            port=int(data["port"]),
            binary=str(data["binary"]),
            started_at=float(data["started_at"]),
        )
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        # A corrupt state file proves nothing about the process. Behave as if
        # there is no state, but keep the port-ownership check below as the
        # real guard.
        return None


def _write_state(slug: str, state: RunnerState) -> None:
    _state_root().mkdir(parents=True, exist_ok=True)
    tmp = RunnerState.path(slug).with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(state), indent=2), encoding="utf-8")
    os.replace(tmp, RunnerState.path(slug))


def ensure_runner(slug: str, spec: RunnerSpec) -> str:
    """Return the loopback endpoint the role should be routed to.

    Reuses a live dx-owned runner; spawns one otherwise. Raises RunnerError
    on any ambiguity — never guesses, never kills what it does not own.
    """
    state = _read_state(slug)
    if state is not None:
        if _pid_alive(state.pid) and _healthy(state.port):
            return f"http://127.0.0.1:{state.port}"
        # Stale state: our process died (or the file is corrupt). The port
        # must now be free, or someone else took it while we were away.
        if _port_accepting(state.port):
            raise RunnerError(
                f"runner for {slug!r}: state file names pid {state.pid} (dead) "
                f"but port {state.port} is answering. Refusing to start: the "
                f"port belongs to a process dx does not own."
            )
        RunnerState.path(slug).unlink(missing_ok=True)

    if _port_accepting(spec.port):
        raise RunnerError(
            f"runner for {slug!r}: port {spec.port} is already in use and no "
            f"dx state file owns it. Refusing to kill a stranger's process — "
            f"free the port or pick another runner.port."
        )

    binary = Path(spec.binary).expanduser()
    if not binary.is_file():
        raise RunnerError(
            f"runner for {slug!r}: binary {binary} does not exist. "
            f"The manifest must point at a real llama-server."
        )

    _state_root().mkdir(parents=True, exist_ok=True)
    log = RunnerState.log_path(slug).open("ab")
    env = dict(os.environ)
    env.update(spec.env)
    argv = [str(binary), *spec.args, "--port", str(spec.port), "--host", "127.0.0.1"]
    try:
        proc = subprocess.Popen(
            argv,
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
    except OSError as exc:
        log.close()
        raise RunnerError(
            f"runner for {slug!r}: failed to exec {binary}: {exc}"
        ) from exc
    finally:
        log.close()

    deadline = time.monotonic() + spec.startup_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RunnerError(
                f"runner for {slug!r}: llama-server exited early with code "
                f"{proc.returncode}; see {RunnerState.log_path(slug)}."
            )
        if _healthy(spec.port):
            _write_state(
                slug,
                RunnerState(
                    pid=proc.pid,
                    port=spec.port,
                    binary=str(binary),
                    started_at=time.time(),
                ),
            )
            return f"http://127.0.0.1:{spec.port}"
        time.sleep(1.0)

    proc.terminate()
    raise RunnerError(
        f"runner for {slug!r}: llama-server did not become healthy within "
        f"{spec.startup_s:.0f}s (large models can exceed the 300s default; "
        f"set runner.startup_s higher). Log: {RunnerState.log_path(slug)}"
    )


def stop_runner(slug: str) -> bool:
    """Stop the dx-owned runner for ``slug``. Returns True if one was stopped."""
    state = _read_state(slug)
    if state is None:
        return False
    stopped = False
    if _pid_alive(state.pid):
        os.kill(state.pid, signal.SIGTERM)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and _pid_alive(state.pid):
            time.sleep(0.2)
        if _pid_alive(state.pid):
            os.kill(state.pid, signal.SIGKILL)
        stopped = True
    RunnerState.path(slug).unlink(missing_ok=True)
    return stopped


def runner_status(slug: str) -> str:
    state = _read_state(slug)
    if state is None:
        return f"{slug}: no runner"
    alive = _pid_alive(state.pid)
    healthy = alive and _healthy(state.port)
    age_min = (time.time() - state.started_at) / 60.0
    cond = "healthy" if healthy else ("alive, not healthy" if alive else "dead")
    return (
        f"{slug}: pid {state.pid} port {state.port} {cond} "
        f"({age_min:.0f} min) log {RunnerState.log_path(slug)}"
    )
