"""`dx.gui_verification.v2` evidence bundles and store hygiene."""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from dx.evidence import (
    JOURNEY_DEFAULT_BOUNDARY,
    JOURNEY_SCHEMA,
    Check,
    EvidenceError,
    JourneyVerificationBundle,
    bundle_digest,
    summarize_store,
    write_journey_bundle,
)


def _bundle(**kw) -> JourneyVerificationBundle:
    base = dict(
        task_id="T-J1",
        title="GUI journey — matter-intake",
        passed=True,
        verdict="met",
        source_head="a" * 40,
        journey={
            "journey_id": "matter-intake",
            "journey_version": 2,
            "spec_path": "tests/journeys/matter-intake.yaml",
            "spec_sha256": "b" * 64,
            "surface": "web_cdp",
            "approval_tier": {"tier": "two-human"},
        },
        steps=[
            {
                "index": 0,
                "id": "open-intake",
                "risk": "T0",
                "locator_rung": None,
                "outcome": "met",
                "postconditions": [{"kind": "route", "ok": True}],
            }
        ],
        checks={"mechanical_postconditions_met": Check(ok=True, detail="1/1")},
        text_artifacts={"journey.spec.yaml": "version: 2\nid: matter-intake\n"},
        binary_artifacts={"steps/000-open-intake/post-frame.png": b"\x89PNG\r\n\x1a\n"},
    )
    base.update(kw)
    return JourneyVerificationBundle(**base)


class TestJourneyBundle:
    def test_manifest_shape_and_artifacts(self, tmp_path: Path):
        out = write_journey_bundle(_bundle(), tmp_path, now="2026-12-11T22:00:00Z")
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["schema"] == JOURNEY_SCHEMA
        assert manifest["result"]["passed"] is True
        assert manifest["result"]["steps_completed"] == 1
        assert manifest["journey_verification"]["journey_id"] == "matter-intake"
        assert manifest["boundary"] == list(JOURNEY_DEFAULT_BOUNDARY)
        sums = (out / "SHA256SUMS").read_text(encoding="utf-8")
        assert "artifacts/journey.spec.yaml" in sums
        assert "artifacts/steps/000-open-intake/post-frame.png" in sums
        subprocess.run(["shasum", "-a", "256", "-c", "SHA256SUMS"], cwd=out, check=True,
                       capture_output=True, timeout=15)

    def test_tampering_with_a_step_artifact_changes_bundle_digest(self, tmp_path: Path):
        out = write_journey_bundle(_bundle(), tmp_path)
        before = bundle_digest(out)
        frame = out / "artifacts" / "steps" / "000-open-intake" / "post-frame.png"
        frame.write_bytes(b"tampered")
        sums_before = (out / "SHA256SUMS").read_text(encoding="utf-8")
        assert hashlib.sha256(frame.read_bytes()).hexdigest() not in sums_before
        assert bundle_digest(out) == before
        result = subprocess.run(["shasum", "-a", "256", "-c", "SHA256SUMS"], cwd=out,
                                capture_output=True, text=True, timeout=15)
        assert result.returncode != 0

    def test_empty_boundary_is_refused(self, tmp_path: Path):
        with pytest.raises(EvidenceError, match="boundary"):
            write_journey_bundle(_bundle(boundary=()), tmp_path)
        assert not any(tmp_path.iterdir())

    def test_redaction_applies_to_v2_artifacts_and_manifest(self, tmp_path: Path):
        secret = "sk-live-abcdef1234567890"
        out = write_journey_bundle(
            _bundle(text_artifacts={"journey.spec.yaml": f"token: {secret}\n"}), tmp_path
        )
        stored = (out / "artifacts" / "journey.spec.yaml").read_text(encoding="utf-8")
        assert secret not in stored
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        assert "redaction" in manifest

    def test_outcome_unknown_is_surfaced_in_result(self, tmp_path: Path):
        out = write_journey_bundle(
            _bundle(passed=False, verdict="outcome_unknown",
                    steps=[{"index": 0, "id": "submit", "risk": "T2", "outcome": "outcome_unknown"}]),
            tmp_path,
        )
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["result"]["outcome_unknown"] is True
        assert manifest["result"]["steps_completed"] == 0


class TestStoreHygiene:
    def test_v2_bundles_count_as_referenceable_against_pruning(self, tmp_path: Path):
        write_journey_bundle(_bundle(), tmp_path)
        summary = summarize_store(tmp_path)
        assert summary.total == 1
        assert summary.referenceable == 1
        assert summary.by_family[JOURNEY_SCHEMA] == 1
