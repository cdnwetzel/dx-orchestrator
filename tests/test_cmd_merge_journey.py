"""`dx merge --journey`: pre-signature binding of dx.gui_verification.v2."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from conftest import SOFTWARE_MECHANISM
from dx.cli import build_parser
from dx.ledger_utils import SignerIdentity

REVIEWER = SignerIdentity(
    fingerprint="F" * 40,
    uid="Bob Reviewer <bob@example.invalid>",
    residency="software",
    mechanism=SOFTWARE_MECHANISM,
)


def _refresh_stub_head(ledger: Path) -> str:
    """Recompute the real chain head and point the stub verifier at it."""
    prev = "0" * 64
    rows = []
    for line in (ledger / "ledger.jsonl").read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        row.pop("prev_hash", None)
        rows.append(row)
    for row in rows:
        row["prev_hash"] = prev
        canonical = json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        prev = hashlib.sha256(canonical.encode()).hexdigest()
    (ledger / "tools" / "verify_chain.py").write_text(
        "import sys\n"
        "print('Chain OK')\n"
        f"print('Ledger head hash: {prev}')\n",
        encoding="utf-8",
    )
    return prev


def _spec_dict(expected_banner: str = "Matter created") -> dict:
    return {
        "version": 2,
        "id": "matter-intake",
        "title": "Matter intake",
        "role_owner": "sdet",
        "require_approval_tier": "two-human",
        "target": {"surface": "web_cdp", "base_url": "http://127.0.0.1:4173"},
        "state_script": "() => ({ banner: document.querySelector('.toast')?.textContent })",
        "steps": [
            {"id": "submit", "action": {"kind": "click", "role": "button", "name": "Create"},
             "risk": "T2", "expect_state": {"banner": expected_banner}},
        ],
    }


@pytest.fixture
def bound_journey(tmp_path, fake_ledger, monkeypatch):
    """Run a real fixture journey via the CLI and bind it into fake_ledger."""
    spec_path = tmp_path / "matter-intake.yaml"
    spec_dict = _spec_dict()
    # Use windows_fixture so the CLI run is hermetic and needs no Chrome.
    spec_dict["target"] = {"surface": "windows_fixture"}
    spec_dict["steps"] = [
        {"id": "seed", "action": {"kind": "prepare_fixture_workspace"}, "risk": "T0",
         "expect_files": ["share/writs-today.txt"]}
    ]
    spec_path.write_text(yaml.safe_dump(spec_dict, sort_keys=False), encoding="utf-8")

    candidate = "e" * 40  # matches the EXECUTED row in conftest.fake_ledger
    evidence_dir = tmp_path / "evidence"
    monkeypatch.setenv("DX_LEDGER_REPO", str(fake_ledger))
    monkeypatch.setenv("DX_EVIDENCE_DIR", str(evidence_dir))
    args = build_parser().parse_args([
        "verify-gui", "--journey", str(spec_path), "--task", "T-TEST",
        "--source-head", candidate, "--bind-ledger", str(fake_ledger), "--json",
    ])
    with pytest.raises(SystemExit) as exc:
        args.func(args)
    assert exc.value.code == 0

    head = _refresh_stub_head(fake_ledger)
    msg = fake_ledger / "approvals" / "T-TEST.code_review.msg"
    msg.write_text(f"T-TEST{head}code_review", encoding="utf-8")

    def _merge(*extra, signer=REVIEWER):
        monkeypatch.setattr("dx.cmd_merge.verify_detached_signature", lambda s, m, r: signer)
        merge_args = build_parser().parse_args(["merge", "T-TEST", "--journey", str(spec_path), *extra])
        merge_args.func(merge_args)

    return spec_path, fake_ledger, evidence_dir, _merge


class TestPreSignatureJourneyGate:
    def test_green_bound_journey_passes_merge_gate(self, bound_journey, capsys):
        _, _, _, merge = bound_journey
        with pytest.raises(SystemExit) as exc:
            merge()
        assert exc.value.code == 0
        assert "Journey GUI evidence bound" in capsys.readouterr().out

    def test_missing_ledger_binding_is_refused(self, bound_journey, tmp_path, capsys):
        spec_path, ledger, _, merge = bound_journey
        rows = [json.loads(x) for x in (ledger / "ledger.jsonl").read_text().splitlines()]
        (ledger / "ledger.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows if r.get("action") != "EVIDENCE")
        )
        _refresh_stub_head(ledger)
        with pytest.raises(SystemExit) as exc:
            merge()
        assert exc.value.code == 1
        assert "no ledger-bound dx.gui_verification.v2" in capsys.readouterr().err

    def test_edited_spec_after_verification_is_refused(self, bound_journey, capsys):
        spec_path, _, _, merge = bound_journey
        spec_path.write_text(spec_path.read_text() + "\n# weakened after run\n", encoding="utf-8")
        with pytest.raises(SystemExit) as exc:
            merge()
        assert exc.value.code == 1
        assert "changed after verification" in capsys.readouterr().err

    def test_different_candidate_commit_is_refused(self, bound_journey, capsys):
        _, ledger, _, merge = bound_journey
        queue_file = ledger / "queue" / "T-TEST.json"
        queue = json.loads(queue_file.read_text())
        queue["sha"] = "f" * 40
        queue_file.write_text(json.dumps(queue))
        rows = [json.loads(x) for x in (ledger / "ledger.jsonl").read_text().splitlines()]
        for row in rows:
            if row.get("action") == "EXECUTED":
                row["sha"] = "f" * 40
        (ledger / "ledger.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        head = _refresh_stub_head(ledger)
        (ledger / "approvals" / "T-TEST.code_review.msg").write_text(f"T-TEST{head}code_review")
        with pytest.raises(SystemExit) as exc:
            merge()
        assert exc.value.code == 1
        assert "never admits another" in capsys.readouterr().err

    def test_tampered_frame_in_bundle_is_refused(self, bound_journey, capsys):
        _, _, evidence_dir, merge = bound_journey
        state_files = list((evidence_dir / "T-TEST").glob("*/artifacts/steps/*/pre-state.json"))
        assert state_files
        state_files[0].write_text('{"tampered": true}')
        with pytest.raises(SystemExit) as exc:
            merge()
        assert exc.value.code == 1
        assert "failed its SHA256SUMS check" in capsys.readouterr().err

    def test_deleted_bundle_is_refused(self, bound_journey, capsys):
        import shutil

        _, _, evidence_dir, merge = bound_journey
        shutil.rmtree(evidence_dir / "T-TEST")
        with pytest.raises(SystemExit) as exc:
            merge()
        assert exc.value.code == 1
        assert "is missing from" in capsys.readouterr().err

    def test_failed_journey_does_not_bind_evidence_row(self, tmp_path, fake_ledger, capsys):
        spec_path = tmp_path / "fail.yaml"
        data = _spec_dict()
        data["target"] = {"surface": "windows_fixture"}
        data["steps"] = [
            {"id": "bad", "action": {"kind": "prepare_fixture_workspace"}, "risk": "T0",
             "expect_files": ["share/does-not-exist.txt"]}
        ]
        spec_path.write_text(yaml.safe_dump(data, sort_keys=False))
        args = build_parser().parse_args([
            "verify-gui", "--journey", str(spec_path), "--task", "T-TEST",
            "--bind-ledger", str(fake_ledger), "--json",
        ])
        with pytest.raises(SystemExit) as exc:
            args.func(args)
        assert exc.value.code == 1
        rows = [json.loads(x) for x in (fake_ledger / "ledger.jsonl").read_text().splitlines()]
        assert not any(r.get("action") == "EVIDENCE" for r in rows)
        assert json.loads(capsys.readouterr().out)["verdict"] == "not_met"


@pytest.mark.parametrize(
    ("mutation", "expected_error"),
    [
        ({"schema": "dx.gui_verification.v1"}, "has schema"),
        ({"source_head": "e" * 12}, "expected T-TEST@"),
        ({"task_id": "T-OTHER"}, "names task 'T-OTHER'"),
        ({"journey_id": "other-journey"}, "journey_id/spec_sha256"),
        ({"outcome_unknown": True}, "did not pass cleanly"),
    ],
)
def test_bound_bundle_with_mismatched_manifest_fields_is_refused(
    bound_journey, capsys, mutation, expected_error
):
    from dx.evidence import bundle_digest

    _, ledger, evidence_dir, merge = bound_journey
    manifest_path = next((evidence_dir / "T-TEST").glob("*/manifest.json"))
    manifest = json.loads(manifest_path.read_text())
    if "journey_id" in mutation:
        manifest["journey_verification"]["journey_id"] = mutation["journey_id"]
    elif "outcome_unknown" in mutation:
        manifest["result"]["outcome_unknown"] = True
    else:
        manifest.update(mutation)
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")

    bundle_dir = manifest_path.parent
    sums_path = bundle_dir / "SHA256SUMS"
    new_hash = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    lines = [
        f"{new_hash}  manifest.json" if line.endswith("  manifest.json") else line
        for line in sums_path.read_text().splitlines()
    ]
    sums_path.write_text("\n".join(lines) + "\n")
    new_digest = bundle_digest(bundle_dir)

    rows = [json.loads(x) for x in (ledger / "ledger.jsonl").read_text().splitlines()]
    for row in rows:
        if row.get("action") == "EVIDENCE":
            row["evidence"] = row["evidence"].replace(
                row["evidence"].split("sha256:")[1].split()[0], new_digest
            )
    (ledger / "ledger.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    head = _refresh_stub_head(ledger)
    (ledger / "approvals" / "T-TEST.code_review.msg").write_text(f"T-TEST{head}code_review")

    with pytest.raises(SystemExit) as exc:
        merge()
    assert exc.value.code == 1
    assert expected_error in capsys.readouterr().err
