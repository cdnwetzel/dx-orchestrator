"""Strict loader for `version: 2` GUI journey specs."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from dx.journey_spec import JourneySpecError, load_journey_spec


def _valid_web() -> dict:
    return {
        "version": 2,
        "id": "matter-intake-happy-path",
        "title": "Clerk creates a matter",
        "role_owner": "sdet",
        "require_approval_tier": "two-human",
        "target": {
            "surface": "web_cdp",
            "base_url": "http://127.0.0.1:4173",
            "viewport": [1280, 900],
            "observer_attestation": "required",
        },
        "state_script": "() => ({ route: location.pathname })",
        "budgets": {
            "max_steps": 4,
            "step_timeout_s": 15,
            "vlms_max": 1,
            "system2_circuit": {"max_consecutive_failures": 3, "open_ticks": 10},
        },
        "on_mismatch": {"resnapshot": True, "max_retries": 1, "fail_closed": True},
        "steps": [
            {
                "id": "open-intake",
                "action": {"kind": "navigate", "url": "/matters/new"},
                "risk": "T0",
                "expect_state": {"route": "/matters/new"},
            },
            {
                "id": "submit",
                "action": {"kind": "click", "role": "button", "name": "Create Matter"},
                "risk": "T2",
                "expect_state": {"route": "/matters", "banner_contains": "Matter created"},
                "preconditions": [{"field_equals": {"[name=clientName]": "Test Client 001"}}],
                "idempotency": {"mode": "verify_before_resubmit", "unique_key": "Test Client 001"},
                "settle": {"predicate": "banner != null", "quiet_ms": 300, "timeout_s": 10},
                "vlm_checkpoint": {"prompt": "Success banner visible?", "consensus": False},
            },
        ],
    }


def _write(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "journey.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


class TestValidSpecs:
    def test_valid_web_spec_loads_with_normalized_fields(self, tmp_path: Path):
        spec = load_journey_spec(_write(tmp_path, _valid_web()))
        assert spec.journey_id == "matter-intake-happy-path"
        assert spec.target.surface == "web_cdp"
        assert spec.target.viewport == (1280, 900)
        assert len(spec.steps) == 2
        assert spec.steps[1].idempotency is not None
        assert spec.steps[1].idempotency.mode == "verify_before_resubmit"
        assert spec.budgets.system2_max_consecutive_failures == 3
        assert len(spec.sha256) == 64

    def test_valid_windows_fixture_spec_loads(self, tmp_path: Path):
        data = {
            "version": 2,
            "id": "offline-writs",
            "title": "Offline writs fixture",
            "role_owner": "sdet",
            "target": {
                "surface": "windows_fixture",
                "isolation": {"root": "C:\\Temp\\writs-e2e"},
            },
            "steps": [
                {
                    "id": "seed",
                    "action": {"kind": "prepare_fixture_workspace"},
                    "risk": "T0",
                    "expect_files": ["writs-today.txt"],
                }
            ],
        }
        spec = load_journey_spec(_write(tmp_path, data))
        assert spec.target.surface == "windows_fixture"
        assert spec.steps[0].expect_files == ("writs-today.txt",)


class TestRefusals:
    def test_unknown_top_level_key_is_refused(self, tmp_path: Path):
        data = _valid_web()
        data["retry_forever"] = True
        with pytest.raises(JourneySpecError, match="unknown key.*retry_forever"):
            load_journey_spec(_write(tmp_path, data))

    def test_misspelled_expect_key_is_refused_not_silently_ignored(self, tmp_path: Path):
        data = _valid_web()
        data["steps"][0]["expct_state"] = {"route": "/typo"}
        with pytest.raises(JourneySpecError, match="expct_state"):
            load_journey_spec(_write(tmp_path, data))

    def test_web_cdp_without_base_url_refuses_no_default_host(self, tmp_path: Path):
        data = _valid_web()
        del data["target"]["base_url"]
        with pytest.raises(JourneySpecError, match="no default host"):
            load_journey_spec(_write(tmp_path, data))

    def test_unsupported_version_is_refused(self, tmp_path: Path):
        data = _valid_web()
        data["version"] = 1
        with pytest.raises(JourneySpecError, match="unsupported version"):
            load_journey_spec(_write(tmp_path, data))

    def test_duplicate_step_ids_are_refused(self, tmp_path: Path):
        data = _valid_web()
        data["steps"][1]["id"] = data["steps"][0]["id"]
        with pytest.raises(JourneySpecError, match="unique"):
            load_journey_spec(_write(tmp_path, data))

    def test_invalid_risk_tier_is_refused(self, tmp_path: Path):
        data = _valid_web()
        data["steps"][0]["risk"] = "T9"
        with pytest.raises(JourneySpecError, match="risk"):
            load_journey_spec(_write(tmp_path, data))

    def test_action_kind_from_another_surface_is_refused(self, tmp_path: Path):
        data = _valid_web()
        data["steps"][0]["action"] = {"kind": "drop_download_fixture", "source": "x.pdf"}
        with pytest.raises(JourneySpecError, match="not valid on surface"):
            load_journey_spec(_write(tmp_path, data))

    def test_t3_action_is_loadable_so_the_gatekeeper_can_hard_block_it(self, tmp_path: Path):
        data = _valid_web()
        data["steps"][0]["risk"] = "T3"
        spec = load_journey_spec(_write(tmp_path, data))
        assert spec.steps[0].risk == "T3"

    def test_step_count_over_budget_is_refused(self, tmp_path: Path):
        data = _valid_web()
        data["budgets"]["max_steps"] = 1
        with pytest.raises(JourneySpecError, match="max_steps"):
            load_journey_spec(_write(tmp_path, data))

    def test_vlm_count_over_budget_is_refused(self, tmp_path: Path):
        data = _valid_web()
        data["budgets"]["vlms_max"] = 0
        with pytest.raises(JourneySpecError, match="vlms_max"):
            load_journey_spec(_write(tmp_path, data))

    def test_boolean_disguised_as_int_is_refused(self, tmp_path: Path):
        data = _valid_web()
        data["budgets"]["step_timeout_s"] = True
        with pytest.raises(JourneySpecError, match="step_timeout_s"):
            load_journey_spec(_write(tmp_path, data))

    def test_malformed_yaml_names_the_file(self, tmp_path: Path):
        path = tmp_path / "broken.yaml"
        path.write_text("version: 2\nsteps: [unclosed\n", encoding="utf-8")
        with pytest.raises(JourneySpecError, match="broken.yaml"):
            load_journey_spec(path)

    def test_missing_file_is_refused(self, tmp_path: Path):
        with pytest.raises(JourneySpecError, match="cannot read"):
            load_journey_spec(tmp_path / "absent.yaml")
