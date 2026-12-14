"""Strict loader for `version: 2` GUI journey specs."""

from __future__ import annotations

import json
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


class TestMutatingPostconditionGuard:
    @pytest.mark.parametrize("risk", ["T1", "T2"])
    @pytest.mark.parametrize(
        "action",
        [
            {"kind": "click", "role": "button", "name": "Go"},
            {"kind": "fill_form", "fields": [{"role": "textbox", "name": "X", "value": "1"}]},
            {"kind": "press_key", "role": "textbox", "name": "X", "key": "Enter"},
        ],
    )
    def test_mutating_web_steps_without_postconditions_rejected(self, tmp_path, action, risk):
        data = _valid_web()
        data["steps"] = [{"id": "act", "action": action, "risk": risk}]
        with pytest.raises(JourneySpecError, match="must declare at least one mechanical"):
            load_journey_spec(_write(tmp_path, data))

    @pytest.mark.parametrize("risk", ["T0", "T1", "T2"])
    @pytest.mark.parametrize("kind", ["click_uia", "fill_uia", "press_key"])
    def test_windows_uia_mutating_guard(self, tmp_path, kind, risk):
        data = _valid_web()
        data["target"] = {"surface": "windows_uia"}
        action = {"kind": kind, "control": {"automation_id": "go"}}
        step = {"id": "act", "action": action, "risk": risk}
        data["steps"] = [step]
        if risk == "T0":
            step["postconditions"] = [{"control_present": {"automation_id": "stop"}}]
            with pytest.raises(JourneySpecError, match="cannot be tiered risk T0"):
                load_journey_spec(_write(tmp_path, data))
            return
        with pytest.raises(JourneySpecError, match="must declare at least one mechanical"):
            load_journey_spec(_write(tmp_path, data))
        step["postconditions"] = [{"control_present": {"automation_id": "stop", "enabled": True}}]
        assert load_journey_spec(_write(tmp_path, data)).steps[0].risk == risk

    @pytest.mark.parametrize(
        "extra",
        [
            {"postconditions": []},
            {"postconditions": [{"env_equals": {"MODE": "test"}}]},
            {"expect": {}},
            {"expect_fields": {}},
            {"expect_files": []},
            {"expect_log_row": {}},
        ],
    )
    def test_empty_or_env_only_guards_rejected(self, tmp_path, extra):
        data = _valid_web()
        data["steps"] = [
            {
                "id": "act",
                "action": {"kind": "click", "role": "button", "name": "Go"},
                "risk": "T1",
                **extra,
            }
        ]
        with pytest.raises(JourneySpecError, match="must declare at least one mechanical"):
            load_journey_spec(_write(tmp_path, data))

    def test_no_browser_launched_only_on_fixture_surface(self, tmp_path):
        data = _valid_web()
        data["steps"] = [
            {
                "id": "act",
                "action": {"kind": "click", "role": "button", "name": "Go"},
                "risk": "T1",
                "postconditions": [{"no_browser_launched": True}],
            }
        ]
        with pytest.raises(JourneySpecError, match="only valid on windows_fixture"):
            load_journey_spec(_write(tmp_path, data))

    @pytest.mark.parametrize(
        "cond",
        [
            {"control_present": {"automation_id": ""}},
            {"control_present": {"automation_id": "   "}},
            {"control_present": {"automation_id": "stop", "enabled": "true"}},
            {"control_present": {"automation_id": "stop", "enabled": 1}},
            {"control_present": {"automation_id": "stop", "enabled": None}},
            {"control_present": {"automation_id": "stop", "extra": 1}},
            {"control_present": {"enabled": True}},
        ],
    )
    def test_malformed_control_present_rejected(self, tmp_path, cond):
        data = _valid_web()
        data["steps"][1]["postconditions"] = [cond]
        with pytest.raises(JourneySpecError, match="control_present"):
            load_journey_spec(_write(tmp_path, data))

    @pytest.mark.parametrize("field", ["expect", "expect_ui", "expect_state"])
    @pytest.mark.parametrize("bad", [[], "", 0, {"route": None}])
    def test_malformed_expect_mappings_rejected(self, tmp_path, field, bad):
        data = _valid_web()
        data["steps"][1][field] = bad
        with pytest.raises(JourneySpecError):
            load_journey_spec(_write(tmp_path, data))

    def test_non_mutating_steps_need_no_postconditions(self, tmp_path):
        data = _valid_web()
        data["steps"] = [
            {"id": "open", "action": {"kind": "navigate", "url": "/matters/new"}, "risk": "T0"},
            {"id": "wait", "action": {"kind": "wait_for", "role": "textbox", "name": "OK"}, "risk": "T1"},
        ]
        assert len(load_journey_spec(_write(tmp_path, data)).steps) == 2


class TestBrowserTransportProbeAndSemanticLocators:
    def test_css_fill_form_rejected_and_semantic_accepted(self, tmp_path: Path):
        data = _valid_web()
        data["steps"] = [{
            "id": "fill", "risk": "T2",
            "action": {"kind": "fill_form", "fields": {"#case": "1"}},
            "expect_state": {"ok": True},
        }]
        with pytest.raises(JourneySpecError, match="CSS selectors are not allowed"):
            load_journey_spec(_write(tmp_path, data))
        data["steps"][0]["action"]["fields"] = [{"role": "textbox", "name": "Case", "value": "1"}]
        assert load_journey_spec(_write(tmp_path, data)).steps[0].action["fields"][0]["name"] == "Case"

    def test_non_loopback_mutating_web_requires_unexpired_matching_probe(self, tmp_path: Path):
        import time

        data = _valid_web()
        data["target"]["base_url"] = "https://portal.example"
        with pytest.raises(JourneySpecError, match="transport_probe is required"):
            load_journey_spec(_write(tmp_path, data))
        probe = {
            "version": 1, "origin": "https://portal.example", "verdict": "headed-ok",
            "probed_at": time.time(), "ttl_days": 1.0, "probe_evidence_sha256": "c" * 64,
        }
        (tmp_path / "probe.json").write_text(json.dumps(probe))
        data["target"]["transport_probe"] = "probe.json"
        spec = load_journey_spec(_write(tmp_path, data))
        assert spec.target.transport_probe_sha256 and len(spec.target.transport_probe_sha256) == 64
        probe["origin"] = "https://other.example"
        (tmp_path / "probe.json").write_text(json.dumps(probe))
        with pytest.raises(JourneySpecError, match="does not match base_url origin"):
            load_journey_spec(_write(tmp_path, data))
