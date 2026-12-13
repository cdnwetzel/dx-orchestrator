"""Cross-platform advisory lock helper: CLI imports cleanly without POSIX-only fcntl."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from dx._filelock import lock_exclusive, unlock
from dx.learn_bridge import CycleLockBusy, cycle_lock


def test_cli_imports_and_help_runs_without_fcntl():
    code = (
        "import sys; sys.modules['fcntl'] = None; "
        "import dx.cli; sys.argv = ['dx', 'verify-gui', '--help']; "
        "dx.cli.main()"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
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


def test_journey_error_output_survives_cp1252_console(tmp_path: Path, monkeypatch):
    import argparse
    import io

    from dx.cmd_verify_journey import run_journey_command

    err_buf = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    out_buf = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr("sys.stderr", err_buf)
    monkeypatch.setattr("sys.stdout", out_buf)
    args = argparse.Namespace(
        journey=str(tmp_path / "missing.yaml"), json=False, evidence_dir=str(tmp_path)
    )
    with pytest.raises(SystemExit):
        run_journey_command(args)
    err_buf.flush()
    assert "journey spec error" in err_buf.buffer.getvalue().decode("cp1252")
