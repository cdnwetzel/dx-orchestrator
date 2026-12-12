"""D-29: dx writes a terminal INCOMPLETE row on failure and zero-diff success."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from dx.cli import build_parser
from dx.executed import ExecutedError, record_incomplete
from dx.ledger_state import current_state, task_rows
from dx.ledger_writer import GENESIS_PREV, append_row, build_row, canonical, read_head


@pytest.fixture
def ledger(tmp_path: Path) -> Path:
    led = tmp_path / "ledger"
    (led / "queue").mkdir(parents=True)
    genesis = build_row(
        action="GENESIS",
        task_id="GENESIS",
        prev_hash=GENESIS_PREV,
        author_human="Ada Author",
        evidence="genesis",
        ts="2026-01-01T00:00:00Z",
    )
    (led / "ledger.jsonl").write_text(canonical(genesis) + "\n", encoding="utf-8")
    for args in (
        ("init", "-q", "-b", "main"),
        ("config", "user.email", "t@e.invalid"),
        ("config", "user.name", "t"),
        ("add", "-A"),
        ("commit", "-qm", "genesis"),
    ):
        subprocess.run(["git", "-C", str(led), *args], check=True, capture_output=True)
    append_row(
        led,
        build_row(
            action="ADMITTED",
            task_id="T-0077",
            prev_hash=read_head(led / "ledger.jsonl"),
            author_human="Chris Wetzel",
            author_seat="S1",
            evidence="mode=TEST ADMITTED",
            ts="2026-12-11T00:00:00Z",
        ),
    )
    (led / "queue" / "T-0077.json").write_text(
        json.dumps({"task_id": "T-0077", "approve_role": "code_review", "state": "ADMITTED"})
    )
    return led


class TestRecordIncomplete:
    def test_writes_incomplete_row_with_exit_elapsed_and_diff_lines(self, ledger: Path):
        record_incomplete(
            ledger,
            "T-0077",
            exit_code=0,
            elapsed_s=62.14,
            diff_lines=0,
            reason="zero_diff_success",
        )
        last = json.loads((ledger / "ledger.jsonl").read_text().splitlines()[-1])
        assert last["action"] == "INCOMPLETE"
        assert last["author_human"] == "Chris Wetzel"
        assert "exit_code=0" in last["evidence"]
        assert "elapsed_s=62.1" in last["evidence"]
        assert "diff_lines=0" in last["evidence"]
        assert "reason=zero_diff_success" in last["evidence"]
        state = current_state(task_rows(ledger, "T-0077"), "T-0077")
        assert state.action == "INCOMPLETE"
        queue = json.loads((ledger / "queue" / "T-0077.json").read_text())
        assert queue["state"] == "INCOMPLETE"

    def test_refuses_duplicate_incomplete_and_closed_task(self, ledger: Path):
        record_incomplete(ledger, "T-0077", exit_code=3, elapsed_s=1.0, diff_lines=0, reason="fail")
        with pytest.raises(ExecutedError, match="already INCOMPLETE"):
            record_incomplete(
                ledger, "T-0077", exit_code=3, elapsed_s=1.0, diff_lines=0, reason="fail"
            )

    def test_readmission_reopens_for_a_later_run(self, ledger: Path):
        record_incomplete(ledger, "T-0077", exit_code=3, elapsed_s=1.0, diff_lines=0, reason="fail")
        append_row(
            ledger,
            build_row(
                action="ADMITTED",
                task_id="T-0077",
                prev_hash=read_head(ledger / "ledger.jsonl"),
                author_human="Chris Wetzel",
                author_seat="S1",
                evidence="rework",
            ),
        )
        record_incomplete(
            ledger, "T-0077", exit_code=0, elapsed_s=5.0, diff_lines=0, reason="zero_diff_success"
        )
        assert current_state(task_rows(ledger, "T-0077"), "T-0077").action == "INCOMPLETE"

    @pytest.mark.parametrize("bad", [(-1, 1.0, 0), (0, -0.1, 0), (0, 1.0, -1)])
    def test_negative_counters_refused(self, ledger: Path, bad):
        with pytest.raises(ExecutedError, match="non-negative"):
            record_incomplete(
                ledger, "T-0077", exit_code=bad[0], elapsed_s=bad[1], diff_lines=bad[2], reason="x"
            )


class TestCmdRunIntegration:
    @pytest.mark.parametrize(
        "pxx_rc,expected_reason", [(3, "pxx_exit_3"), (0, "zero_diff_success")]
    )
    def test_failed_and_zero_diff_runs_leave_incomplete_not_admitted(
        self, ledger: Path, tmp_path: Path, monkeypatch, pxx_rc: int, expected_reason: str
    ):
        scope = tmp_path / "scope"
        scope.mkdir()
        for args in (
            ("init", "-q"),
            ("config", "user.email", "t@e.invalid"),
            ("config", "user.name", "t"),
        ):
            subprocess.run(["git", "-C", str(scope), *args], check=True, capture_output=True)
        (scope / "a.txt").write_text("base\n")
        subprocess.run(["git", "-C", str(scope), "add", "-A"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(scope), "commit", "-qm", "base"], check=True, capture_output=True
        )

        monkeypatch.setattr("dx.cmd_run._resolve_pxx", lambda: "/fake/bin/pxx")
        monkeypatch.setattr("dx.cmd_run.get_ledger_repo_path", lambda: ledger)
        real_run = subprocess.run

        def _fake_run(cmd, env=None, **kw):
            if cmd and cmd[0] == "/fake/bin/pxx":
                return subprocess.CompletedProcess(cmd, pxx_rc)
            return real_run(cmd, env=env, **kw)

        monkeypatch.setattr("dx.cmd_run.subprocess.run", _fake_run)
        monkeypatch.setattr(
            "dx.cmd_run.collect_run_facts",
            lambda *a, **k: type(
                "F", (), {"artifacts": {}, "tests": None, "review": None, "settle": None}
            )(),
        )

        args = build_parser().parse_args(
            [
                "run",
                "T-0077",
                "--required_role",
                "widget-engineer",
                "-m",
                "do nothing",
                "--scope",
                str(scope),
                "--no-commit",
            ]
        )
        if pxx_rc:
            with pytest.raises(SystemExit) as exc:
                args.func(args)
            assert exc.value.code == 3
        else:
            args.func(args)
        state = current_state(task_rows(ledger, "T-0077"), "T-0077")
        assert state.action == "INCOMPLETE"
        last = json.loads((ledger / "ledger.jsonl").read_text().splitlines()[-1])
        assert f"reason={expected_reason}" in last["evidence"]
        assert f"exit_code={pxx_rc}" in last["evidence"]

    def _setup_scope(self, tmp_path: Path, monkeypatch, ledger: Path, pxx_rc: int) -> Path:
        scope = tmp_path / "scope-ne"
        scope.mkdir()
        for args in (
            ("init", "-q"),
            ("config", "user.email", "t@e.invalid"),
            ("config", "user.name", "t"),
        ):
            subprocess.run(["git", "-C", str(scope), *args], check=True, capture_output=True)
        (scope / "a.txt").write_text("base\n")
        subprocess.run(["git", "-C", str(scope), "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(scope), "commit", "-qm", "base"], check=True, capture_output=True)
        monkeypatch.setattr("dx.cmd_run._resolve_pxx", lambda: "/fake/bin/pxx")
        monkeypatch.setattr("dx.cmd_run.get_ledger_repo_path", lambda: ledger)
        real_run = subprocess.run

        def _fake_run(cmd, env=None, **kw):
            if cmd and cmd[0] == "/fake/bin/pxx":
                return subprocess.CompletedProcess(cmd, pxx_rc)
            return real_run(cmd, env=env, **kw)

        monkeypatch.setattr("dx.cmd_run.subprocess.run", _fake_run)
        monkeypatch.setattr(
            "dx.cmd_run.collect_run_facts",
            lambda *a, **k: type(
                "F", (), {"artifacts": {}, "tests": None, "review": None, "settle": None}
            )(),
        )
        return scope

    def test_no_evidence_run_still_records_incomplete(self, ledger: Path, tmp_path: Path, monkeypatch):
        scope = self._setup_scope(tmp_path, monkeypatch, ledger, 3)
        args = build_parser().parse_args(
            ["run", "T-0077", "--required_role", "widget-engineer", "-m", "x",
             "--scope", str(scope), "--no-commit", "--no-evidence"]
        )
        with pytest.raises(SystemExit) as exc:
            args.func(args)
        assert exc.value.code == 3
        last = json.loads((ledger / "ledger.jsonl").read_text().splitlines()[-1])
        assert last["action"] == "INCOMPLETE"
        assert "reason=pxx_exit_3" in last["evidence"]

    def test_ledger_write_error_does_not_mask_task_exit(self, ledger: Path, tmp_path: Path, monkeypatch):
        from dx.ledger_writer import LedgerWriteError

        scope = self._setup_scope(tmp_path, monkeypatch, ledger, 3)

        def _boom(*a, **k):
            raise LedgerWriteError("disk full")

        monkeypatch.setattr("dx.cmd_run.record_incomplete", _boom)
        args = build_parser().parse_args(
            ["run", "T-0077", "--required_role", "widget-engineer", "-m", "x",
             "--scope", str(scope), "--no-commit"]
        )
        with pytest.raises(SystemExit) as exc:
            args.func(args)
        assert exc.value.code == 3
