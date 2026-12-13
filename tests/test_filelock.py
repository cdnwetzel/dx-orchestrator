"""Cross-platform advisory lock helper: CLI imports cleanly without POSIX-only fcntl."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from dx._filelock import lock_exclusive, unlock
from dx.learn_bridge import CycleLockBusy, cycle_lock


def test_cli_imports_and_help_runs_without_fcntl():
    proc = subprocess.run(
        [sys.executable, "-m", "dx.cli", "verify-gui", "--help"], capture_output=True, text=True
    )
    assert proc.returncode == 0 and "--journey" in proc.stdout


def test_cycle_lock_acquires_releases_and_refuses_contention(tmp_path: Path):
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time; from pathlib import Path; from dx.learn_bridge import cycle_lock; "
            "cm = cycle_lock(Path(sys.argv[1])); cm.__enter__(); print('locked', flush=True); time.sleep(10)",
            str(tmp_path),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "locked"
        with pytest.raises(CycleLockBusy), cycle_lock(tmp_path):
            pass
    finally:
        holder.terminate()
        holder.wait(timeout=5)
    with cycle_lock(tmp_path):
        pass


def test_direct_lock_and_unlock(tmp_path: Path):
    with (tmp_path / "direct.lock").open("w") as fh:
        lock_exclusive(fh, blocking=False)
        unlock(fh)
