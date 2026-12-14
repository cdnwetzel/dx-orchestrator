"""Closed-loop journey runner outcomes and fixture execution."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from dx.cmd_verify import Verdict
from dx.journey_runner import (
    EXIT_MET,
    EXIT_NO_VERDICT,
    EXIT_NOT_MET,
    EXIT_OUTCOME_UNKNOWN,
    CdpAdapter,
    FixtureAdapter,
    GateResult,
    Observation,
    StepOutcome,
    run_journey,
)
from dx.journey_spec import JourneySpec, load_journey_spec


def _spec_dict() -> dict:
    return {
        "version": 2,
        "id": "matter-intake",
        "title": "Matter intake",
        "role_owner": "sdet",
        "target": {"surface": "web_cdp", "base_url": "http://127.0.0.1:4173"},
        "state_script": "() => ({})",
        "budgets": {
            "max_steps": 10,
            "step_timeout_s": 2,
            "vlms_max": 2,
            "system2_circuit": {"max_consecutive_failures": 2, "open_ticks": 5},
        },
        "steps": [
            {
                "id": "open",
                "action": {"kind": "navigate", "url": "/new"},
                "risk": "T0",
                "expect_state": {"route": "/new"},
            },
            {
                "id": "submit",
                "action": {"kind": "click", "role": "button", "name": "Create"},
                "risk": "T2",
                "expect_state": {"banner": "Matter created"},
            },
        ],
    }


def _load(tmp_path: Path, data: dict) -> JourneySpec:
    p = tmp_path / "journey.yaml"
    p.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return load_journey_spec(p)


class _ScriptedAdapter:
    surface = "web_cdp"

    def __init__(self, observations: list[Observation], decisions: list[GateResult] | None = None):
        self.observations = list(observations)
        self.decisions = list(decisions or [])
        self.acted: list[str] = []
        self.closed = False

    def observe(self, step) -> Observation:
        if len(self.observations) > 1:
            return self.observations.pop(0)
        return self.observations[0]

    def act(self, step, obs: Observation) -> GateResult:
        self.acted.append(step.id)
        if self.decisions:
            return self.decisions.pop(0)
        return GateResult("approved", "ok")

    def close(self) -> None:
        self.closed = True


class TestRunnerOutcomes:
    def test_green_journey_returns_met_and_zero(self, tmp_path: Path):
        spec = _load(tmp_path, _spec_dict())
        adapter = _ScriptedAdapter(
            [
                Observation({"route": "/new"}, b"png1"),
                Observation({"route": "/new"}, b"png2"),
                Observation({"banner": "Matter created"}, b"png3"),
            ]
        )
        result = run_journey(spec, adapter)
        assert result.passed is True
        assert result.exit_code == EXIT_MET
        assert [s.outcome for s in result.steps] == [StepOutcome.MET, StepOutcome.MET]
        assert adapter.closed is True
        assert "steps/001-submit/post-state.json" in result.text_artifacts
        assert result.binary_artifacts["steps/001-submit/post-frame.png"] == b"png3"

    def test_failed_postcondition_returns_not_met_and_stops(self, tmp_path: Path):
        data = _spec_dict()
        data["steps"].append(
            {"id": "never", "action": {"kind": "navigate", "url": "/x"}, "risk": "T0"}
        )
        spec = _load(tmp_path, data)
        adapter = _ScriptedAdapter(
            [
                Observation({"route": "/new"}, None),
                Observation({"route": "/new"}, None),
                Observation({"banner": "Validation error"}, None),
            ]
        )
        result = run_journey(spec, adapter)
        assert result.passed is False
        assert result.exit_code == EXIT_NOT_MET
        assert result.verdict is StepOutcome.NOT_MET
        assert adapter.acted == ["open", "submit"], "must stop at the failed step"

    def test_t3_action_is_refused_before_actuation(self, tmp_path: Path):
        data = _spec_dict()
        data["steps"][1]["risk"] = "T3"
        spec = _load(tmp_path, data)
        adapter = CdpAdapter.__new__(CdpAdapter)
        gate = adapter.act(spec.steps[1], Observation({}, None))
        assert gate.decision == "refused"
        assert gate.reason_code == "t3_hard_block"

    def test_gatekeeper_refusal_maps_to_refused_exit_1(self, tmp_path: Path):
        spec = _load(tmp_path, _spec_dict())
        adapter = _ScriptedAdapter(
            [Observation({"route": "/new"}, None)],
            [GateResult("approved", "ok"), GateResult("refused", "kill_switch")],
        )
        result = run_journey(spec, adapter)
        assert result.verdict is StepOutcome.REFUSED
        assert result.exit_code == EXIT_NOT_MET
        assert result.steps[-1].gatekeeper == {
            "decision": "refused",
            "reason_code": "kill_switch",
            "approval_ref": None,
        }

    def test_lost_mutating_response_is_outcome_unknown_exit_3_never_retried(self, tmp_path: Path):
        spec = _load(tmp_path, _spec_dict())
        adapter = _ScriptedAdapter(
            [Observation({"route": "/new"}, None)],
            [
                GateResult("approved", "ok"),
                GateResult("outcome_unknown", "cdp_transport_error:lost"),
            ],
        )
        result = run_journey(spec, adapter)
        assert result.verdict is StepOutcome.OUTCOME_UNKNOWN
        assert result.exit_code == EXIT_OUTCOME_UNKNOWN
        assert adapter.acted.count("submit") == 1, "a mutating step must never be auto-resubmitted"

    def test_settle_timeout_is_no_verdict_exit_2(self, tmp_path: Path):
        data = _spec_dict()
        data["steps"][1]["settle"] = {"predicate": "banner != null", "quiet_ms": 0, "timeout_s": 1}
        spec = _load(tmp_path, data)
        adapter = _ScriptedAdapter([Observation({"route": "/new"}, None)])
        result = run_journey(spec, adapter)
        assert result.verdict is StepOutcome.NO_VERDICT
        assert result.exit_code == EXIT_NO_VERDICT
        assert result.steps[-1].settle["timed_out"] is True

    def test_observer_loss_stops_immediately_never_clicks_blind(self, tmp_path: Path):
        data = _spec_dict()
        for i in range(3):
            data["steps"].append(
                {"id": f"s{i}", "action": {"kind": "navigate", "url": "/"}, "risk": "T0"}
            )
        spec = _load(tmp_path, data)

        class _Flaky(_ScriptedAdapter):
            calls = 0

            def observe(self, step):
                self.calls += 1
                if self.calls > 2:
                    from dx._cdp import CdpError

                    raise CdpError("observer wedged")
                return Observation({"route": "/new"}, None)

        adapter = _Flaky([])
        result = run_journey(spec, adapter)
        assert result.verdict is StepOutcome.NO_VERDICT
        assert result.steps[-1].gatekeeper["reason_code"] == "observer wedged"
        assert adapter.acted == ["open"], "must not actuate once perception is lost"

    def test_system2_circuit_trips_after_consecutive_vlm_no_verdicts(self, tmp_path: Path):
        data = _spec_dict()
        data["budgets"]["system2_circuit"] = {"max_consecutive_failures": 1, "open_ticks": 5}
        data["steps"][0]["vlm_checkpoint"] = {"prompt": "OK?", "consensus": False}
        data["steps"][1]["vlm_checkpoint"] = {"prompt": "Saved?", "consensus": False}
        spec = _load(tmp_path, data)
        adapter = _ScriptedAdapter(
            [
                Observation({"route": "/new"}, b"1"),
                Observation({"route": "/new"}, b"2"),
                Observation({"banner": "Matter created"}, b"3"),
            ]
        )
        calls: list[str] = []

        def _dead_vlm(png: bytes, prompt: str) -> tuple[Verdict, str]:
            calls.append(prompt)
            return Verdict.NO_VERDICT, "timeout"

        result = run_journey(spec, adapter, vlm_judge=_dead_vlm)
        # RL-007: mechanical postconditions hold, so VLM no_verdict is advisory.
        assert result.verdict is StepOutcome.MET
        assert result.steps[0].vlm["verdict"] == "no_verdict"
        assert result.steps[1].vlm["reason"] == "system2_circuit_open"
        assert calls == ["OK?"], (
            "circuit breaker must trip on the first no_verdict when threshold=1"
        )

    def test_vlm_verdicts_are_advisory_under_rl007(self, tmp_path: Path):
        data = _spec_dict()
        data["steps"][1]["vlm_checkpoint"] = {"prompt": "Banner visible?", "consensus": False}
        spec = _load(tmp_path, data)
        adapter = _ScriptedAdapter(
            [
                Observation({"route": "/new"}, None),
                Observation({"route": "/new"}, None),
                Observation({"banner": "Matter created"}, b"png"),
            ]
        )
        result = run_journey(
            spec, adapter, vlm_judge=lambda png, prompt: (Verdict.NO_VERDICT, "prose")
        )
        assert result.verdict is StepOutcome.MET
        assert result.passed is True
        assert result.steps[1].vlm["verdict"] == "no_verdict"

        adapter2 = _ScriptedAdapter(
            [
                Observation({"route": "/new"}, None),
                Observation({"route": "/new"}, None),
                Observation({"banner": "Matter created"}, b"png"),
            ]
        )
        result2 = run_journey(spec, adapter2, vlm_judge=lambda png, prompt: (Verdict.NOT_MET, "NO"))
        assert result2.verdict is StepOutcome.MET
        assert result2.steps[1].vlm["verdict"] == "not_met"


class TestOfflineFixtureJourney:
    def test_njcourts_offline_fixture_happy_path_and_rerun(self, tmp_path: Path):
        data = {
            "version": 2,
            "id": "njcourts-writs-offline",
            "title": "Offline writs",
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
                    "expect_files": ["share/writs-today.txt", "share/cls-dockets.txt"],
                },
                {
                    "id": "dup",
                    "action": {"kind": "fill_uia", "text": "G2600600\nG2600600"},
                    "risk": "T1",
                    "expect": {"alert_contains": "listed twice"},
                    "postconditions": [{"no_browser_launched": True}],
                },
                {
                    "id": "partial",
                    "action": {
                        "kind": "drop_download_fixture",
                        "source": "right.pdf",
                        "as_partial": True,
                    },
                    "risk": "T1",
                    "expect": {"filed": False},
                },
                {
                    "id": "wrong",
                    "action": {"kind": "drop_download_fixture", "source": "wrong_docket.pdf"},
                    "risk": "T1",
                    "expect": {"filed": False, "left_in_downloads": True},
                },
                {
                    "id": "right",
                    "action": {"kind": "drop_download_fixture", "source": "right.pdf"},
                    "risk": "T1",
                    "expect_files": ["C:\\Temp\\writs-e2e\\writs\\G2600600\\G2600600_writ.pdf"],
                    "expect_log_row": {
                        "file": "njcourts-writs-log.csv",
                        "fileno": "G2600600",
                        "docket": "MER-DC-004505-26",
                        "forbidden_columns": ["party_name", "debtor_ssn"],
                    },
                },
                {
                    "id": "rerun",
                    "action": {"kind": "click_uia", "name": "Go"},
                    "risk": "T1",
                    "expect": {"action_label": "NO CHANGE / already filed", "overwrite_count": 0},
                },
            ],
        }
        spec = _load(tmp_path, data)
        fixtures = tmp_path / "fixtures"
        fixtures.mkdir()
        (fixtures / "right.pdf").write_bytes(b"%PDF-1.4 stamped")
        (fixtures / "wrong_docket.pdf").write_bytes(b"%PDF-1.4 wrong")
        workspace = tmp_path / "ws"
        result = run_journey(spec, FixtureAdapter(workspace, fixtures, "C:\\Temp\\writs-e2e"))
        assert result.passed is True, json.dumps([s.as_json() for s in result.steps], indent=2)
        assert (workspace / "Downloads" / "wrong_docket.pdf").is_file()
        assert (
            workspace / "writs" / "G2600600" / "G2600600_writ.pdf"
        ).read_bytes() == b"%PDF-1.4 stamped"
        assert not list((workspace / "writs").rglob("* 2*")), (
            "rerun must never overwrite or duplicate"
        )

    def test_fixture_path_traversal_is_refused(self, tmp_path: Path):
        from dx.journey_runner import _workspace_path

        with pytest.raises(ValueError, match="escapes"):
            _workspace_path(tmp_path / "ws", "../../etc/passwd")

    def test_pytest_exit_code_constants_match_cli_contract(self):
        assert (EXIT_MET, EXIT_NOT_MET, EXIT_NO_VERDICT, EXIT_OUTCOME_UNKNOWN) == (0, 1, 2, 3)


class TestCdpAdapter:
    def _adapter(self, tmp_path: Path, eval_results: list) -> tuple[CdpAdapter, list]:
        spec = _load(tmp_path, _spec_dict())
        calls: list[tuple] = []

        class _FakeCdp:
            def evaluate(self, expr):
                calls.append(("eval", expr))
                return eval_results.pop(0) if eval_results else True

            def navigate(self, url):
                calls.append(("nav", url))

            def call(self, method, params=None):
                calls.append((method, params))
                return {}

            def screenshot_png(self):
                return b"png"

            def close(self):
                calls.append(("close",))

        return CdpAdapter(_FakeCdp(), spec, 2.0), calls

    def test_navigate_and_press_key(self, tmp_path: Path):
        adapter, calls = self._adapter(tmp_path, [])
        step = _load(tmp_path, _spec_dict()).steps[0]
        assert adapter.act(step, Observation({}, None)).decision == "approved"
        assert ("nav", "http://127.0.0.1:4173/new") in calls

    def test_fill_form_missing_selector_refuses(self, tmp_path: Path):
        adapter, _ = self._adapter(tmp_path, [False])
        adapter._psoperator_bin = "psoperator"
        adapter._runner = lambda payload: {"decision": "approved", "reason_code": "executed"}
        step = _load(tmp_path, _spec_dict()).steps[0]
        step = type(step)(
            **{
                **step.__dict__,
                "action": {"kind": "fill_form", "fields": [{"role": "textbox", "name": "Missing", "value": "x"}]},
            }
        )
        obs = Observation({"elements": [], "frame_id": 1, "observer_frame_hash": "a" * 64, "url": "http://127.0.0.1:4173/"}, None)
        gate = adapter.act(step, obs)
        assert gate.decision == "refused"
        assert "field_not_found" in gate.reason_code

    def test_click_missing_element_refuses(self, tmp_path: Path):
        adapter, _ = self._adapter(tmp_path, [False])
        adapter._psoperator_bin = "psoperator"
        obs = Observation({"elements": [], "frame_id": 1, "observer_frame_hash": "a" * 64, "url": "http://127.0.0.1:4173/"}, None)
        gate = adapter.act(_load(tmp_path, _spec_dict()).steps[1], obs)
        assert gate.decision == "refused"
        assert "element_not_found" in gate.reason_code

    def test_mutations_route_through_psoperator_without_direct_cdp_writes(self, tmp_path: Path):
        adapter, calls = self._adapter(tmp_path, [])
        sent = []
        adapter._psoperator_bin = "psoperator"
        adapter._runner = lambda payload: sent.append(payload) or {
            "decision": "approved", "reason_code": "executed", "audit_seq": 7,
        }
        spec = _load(tmp_path, _spec_dict())
        obs = Observation(
            {
                "elements": [
                    {"id": "browser-0", "role": "button", "label": "button: Save"},
                    {"id": "browser-1", "role": "textbox", "label": "textbox: Case"},
                ],
                "frame_id": 2,
                "observer_frame_hash": "b" * 64,
                "url": "http://127.0.0.1:4173/",
            },
            None,
        )
        click = type(spec.steps[1])(**{**spec.steps[1].__dict__, "action": {"kind": "click", "role": "button", "name": "Save"}})
        assert adapter.act(click, obs).approval_ref == "psoperator:audit:7"
        fill = type(spec.steps[1])(
            **{**spec.steps[1].__dict__, "action": {"kind": "fill_form", "fields": [{"role": "textbox", "name": "Case", "value": "123"}]}}
        )
        assert adapter.act(fill, obs).decision == "approved"
        assert [s["action"]["target_element_id"] for s in sent] == ["browser-0", "browser-1"]
        assert not any(c[0] == "eval" for c in calls)

    def test_observe_wraps_non_dict_state_extractor_result(self, tmp_path: Path):
        adapter, _ = self._adapter(tmp_path, ["not-a-dict"])
        step = _load(tmp_path, _spec_dict()).steps[0]
        obs = adapter.observe(step)
        assert obs.state["value"] == "not-a-dict" and obs.frame_sha256 is not None


def test_run_checked_checkpoints_begin_complete_and_resume_guards(tmp_path: Path):
    from types import SimpleNamespace

    CheckpointStore = pytest.importorskip("psoperator.runtime.checkpoints").CheckpointStore

    from dx.cmd_verify_journey import _run_checked

    spec = _load(
        tmp_path,
        {
            "version": 2, "id": "cp-proof", "title": "Checkpoint proof", "role_owner": "sdet",
            "target": {"surface": "web_cdp", "base_url": "http://127.0.0.1:4173"},
            "steps": [
                {"id": "nav", "risk": "T0", "action": {"kind": "navigate", "url": "/"}},
                {"id": "go", "risk": "T1", "action": {"kind": "click", "role": "button", "name": "Go"}, "expect_state": {"ok": True}},
            ],
        },
    )
    store = CheckpointStore(tmp_path / "cp.db")

    class _Adapter:
        surface = "web_cdp"
        workspace = None

        def __init__(self):
            self.acted = []

        def observe(self, step):
            return Observation({"ok": True}, None)

        def act(self, step, obs):
            self.acted.append(step.id)
            return GateResult("approved", "ok", approval_ref="psoperator:audit:42" if step.id == "go" else None)

        def close(self):
            pass

    adapter = _Adapter()
    args = SimpleNamespace(resume=None, checkpoint_db=str(tmp_path / "cp.db"), json=True)
    result = _run_checked(args, spec, adapter, None)
    assert result.passed and adapter.acted == ["nav", "go"]
    assert store.get_run(args.checkpoint_run_id).status == "completed"

    adapter2 = _Adapter()
    run2 = store.start_run(spec.sha256, [s.id for s in spec.steps])
    store.begin_step(run2, 0, "nav")
    store.complete_step(run2, 0, status="skipped")
    store.begin_step(run2, 1, "go")
    store.complete_step(run2, 1, status="verified", audit_seq=9)
    args2 = SimpleNamespace(resume=run2, checkpoint_db=str(tmp_path / "cp.db"), json=True)
    resumed = _run_checked(args2, spec, adapter2, None)
    assert resumed.passed and adapter2.acted == [] and args2.resumed_from_step == 2

    bad_hash = spec.path.with_name("other.yaml")
    bad_hash.write_text(spec.raw_text + "\n# changed\n")
    from dx.journey_spec import load_journey_spec
    other = load_journey_spec(bad_hash)
    with pytest.raises(SystemExit) as exit2:
        _run_checked(SimpleNamespace(resume=run2, checkpoint_db=str(tmp_path / "cp.db"), json=True), other, adapter2, None)
    assert exit2.value.code == 2


class TestJourneyCliRefusals:
    def test_observer_required_without_key_exits_2(self, tmp_path: Path, monkeypatch, capsys):
        from dx.cli import build_parser

        monkeypatch.delenv("PSOPERATOR_OBSERVER_ATTESTATION_KEY_PATH", raising=False)
        data = _spec_dict()
        data["target"]["observer_attestation"] = "required"
        spec_path = _load(tmp_path, data).path
        args = build_parser().parse_args(["verify-gui", "--journey", str(spec_path), "--json"])
        with pytest.raises(SystemExit) as exc:
            args.func(args)
        assert exc.value.code == EXIT_NO_VERDICT
        assert "PSOPERATOR_OBSERVER_ATTESTATION_KEY_PATH" in capsys.readouterr().out

    def test_invalid_spec_exits_2_without_writing_bundle(self, tmp_path: Path, capsys):
        from dx.cli import build_parser

        bad = tmp_path / "bad.yaml"
        bad.write_text("version: 2\nsteps: []\n")
        args = build_parser().parse_args(
            ["verify-gui", "--journey", str(bad), "--evidence-dir", str(tmp_path / "ev"), "--json"]
        )
        with pytest.raises(SystemExit) as exc:
            args.func(args)
        assert exc.value.code == EXIT_NO_VERDICT
        assert not (tmp_path / "ev").exists()


class TestPsoperatorAdapterTimeout:
    def test_real_subprocess_timeout_on_mutating_act_is_outcome_unknown(self, tmp_path: Path):
        import sys

        from dx.journey_runner import PsoperatorAdapter

        fake = tmp_path / "fake-psoperator"
        fake.write_text(
            f"#!{sys.executable}\n"
            "import json, sys, time\n"
            "if 'act' in sys.argv[-1]: time.sleep(5)\n"
            "print(json.dumps({'state': {'frame_id': 1}, 'observer': {'frame_hash': 'a' * 64}}))\n"
        )
        fake.chmod(0o755)
        data = _spec_dict()
        data["target"] = {"surface": "windows_uia"}
        data["steps"] = [
            {
                "id": "save",
                "action": {"kind": "click_uia", "target_element_id": "btn-save"},
                "risk": "T1",
                "postconditions": [{"control_present": {"automation_id": "btn-save"}}],
            }
        ]
        spec = _load(tmp_path, data)
        adapter = PsoperatorAdapter(str(fake), timeout_s=0.2)
        result = run_journey(spec, adapter)
        assert result.verdict is StepOutcome.OUTCOME_UNKNOWN
        assert result.exit_code == EXIT_OUTCOME_UNKNOWN

    def test_real_subprocess_invalid_json_on_mutating_act_is_outcome_unknown(self, tmp_path: Path):
        import sys

        from dx.journey_runner import PsoperatorAdapter

        fake = tmp_path / "fake-psoperator-badjson"
        fake.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "if 'act' in sys.argv[-1]: print('not json')\n"
            "else: print(json.dumps({'state': {'frame_id': 1}, 'observer': {'frame_hash': 'a' * 64}}))\n"
        )
        fake.chmod(0o755)
        data = _spec_dict()
        data["target"] = {"surface": "windows_uia"}
        data["steps"] = [
            {
                "id": "save",
                "action": {"kind": "click_uia", "target_element_id": "btn-save"},
                "risk": "T1",
                "postconditions": [{"control_present": {"automation_id": "btn-save"}}],
            }
        ]
        result = run_journey(_load(tmp_path, data), PsoperatorAdapter(str(fake), timeout_s=2.0))
        assert result.verdict is StepOutcome.OUTCOME_UNKNOWN
        assert result.exit_code == EXIT_OUTCOME_UNKNOWN


class TestWebView2JourneyBridge:
    def _fake_psoperator(self, tmp_path: Path, control_value: str) -> Path:
        import sys

        fake = tmp_path / "fake-webview-psoperator"
        observe_reply = json.dumps(
            {
                "state": {
                    "frame_id": 1,
                    "window_handle": 256,
                    "controls": [{"automation_id": "root", "value": control_value}],
                },
                "observer": {"frame_hash": "b" * 64},
            }
        )
        fake.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "req = json.loads(sys.argv[sys.argv.index('--request') + 1])\n"
            "with open(sys.argv[0] + '.log', 'a') as fh: fh.write(json.dumps({'argv': sys.argv, 'req': req}) + '\\n')\n"
            "if req['op'] == 'observe':\n"
            f"    print({observe_reply!r})\n"
            "else:\n"
            "    print(json.dumps({'decision': 'approved', 'reason_code': 'ok'}))\n"
        )
        fake.chmod(0o755)
        return fake

    def _spec(self, tmp_path: Path):
        from dx.journey_spec import load_journey_spec

        raw = """version: 2
id: w1-webview
title: WebView2 W1 bridge
role_owner: sdet
target:
  surface: windows_uia
  uia_provider: webview2
  webview_window_class: "Tauri Window"
steps:
  - id: pin-root
    action:
      kind: fill_uia
      control: { automation_id: root }
      text: 'C:\\Temp\\writs-e2e\\writs'
    risk: T1
    postconditions:
      - { control_value_equals: { automation_id: root, text: 'C:\\Temp\\writs-e2e\\writs' } }
"""
        p = tmp_path / "w1.yaml"
        p.write_text(raw)
        return load_journey_spec(p)

    def test_webview_args_postconditions_and_readback_pass(self, tmp_path: Path):
        from dx.journey_runner import PsoperatorAdapter

        fake = self._fake_psoperator(tmp_path, r"C:\Temp\writs-e2e\writs")
        result = run_journey(
            self._spec(tmp_path), PsoperatorAdapter(str(fake), webview_window_class="Tauri Window")
        )
        assert result.passed
        calls = [
            json.loads(line)
            for line in (tmp_path / "fake-webview-psoperator.log").read_text().splitlines()
        ]
        assert all(
            "--webview-window-class" in c["argv"] and "Tauri Window" in c["argv"] for c in calls
        )
        act = next(c["req"] for c in calls if c["req"]["op"] == "act")
        assert act["expected_window_handle"] == 256
        assert act["postconditions"][0]["control_value_equals"]["automation_id"] == "root"

    def test_webview_readback_mismatch_fails_closed(self, tmp_path: Path):
        from dx.journey_runner import PsoperatorAdapter

        fake = self._fake_psoperator(tmp_path, r"N:\SCAN AUTOMATION")
        result = run_journey(
            self._spec(tmp_path), PsoperatorAdapter(str(fake), webview_window_class="Tauri Window")
        )
        assert not result.passed and result.verdict is StepOutcome.NOT_MET
        failed = [c for c in result.steps[-1].postconditions if not c["ok"]]
        assert failed == [
            {
                "kind": "control_value_equals",
                "automation_id": "root",
                "expected": r"C:\Temp\writs-e2e\writs",
                "actual": r"N:\SCAN AUTOMATION",
                "ok": False,
            }
        ]

    def test_webview_window_class_requires_webview2_provider(self, tmp_path: Path):
        import pytest

        from dx.journey_spec import JourneySpecError, load_journey_spec

        p = tmp_path / "bad.yaml"
        p.write_text(
            "version: 2\nid: bad\ntitle: Bad\nrole_owner: sdet\n"
            "target: {surface: windows_uia, webview_window_class: 'Tauri Window'}\n"
            "steps:\n  - id: s\n    action: {kind: assert_env, name: X, equals: y}\n    risk: T0\n"
        )
        with pytest.raises(JourneySpecError, match="requires uia_provider: webview2"):
            load_journey_spec(p)

    def test_build_adapter_webview_default_and_native(self, tmp_path: Path):
        import argparse

        from dx.cmd_verify_journey import _build_adapter
        from dx.journey_runner import PsoperatorAdapter

        args = argparse.Namespace(psoperator_bin="psoperator")
        webview_spec = self._spec(tmp_path)
        adapter, _, _ = _build_adapter(args, webview_spec)
        assert (
            isinstance(adapter, PsoperatorAdapter)
            and adapter._webview_window_class == "Tauri Window"
        )
        native_raw = webview_spec.raw_text.replace(
            'uia_provider: webview2\n  webview_window_class: "Tauri Window"', "uia_provider: native"
        )
        (tmp_path / "w1.yaml").write_text(native_raw)
        from dx.journey_spec import load_journey_spec

        native_adapter, _, _ = _build_adapter(args, load_journey_spec(tmp_path / "w1.yaml"))
        assert (
            isinstance(native_adapter, PsoperatorAdapter)
            and native_adapter._webview_window_class is None
        )

    def test_load_time_rejects_bad_postconditions_and_surface(self, tmp_path: Path):
        import pytest

        from dx.journey_spec import JourneySpecError, load_journey_spec

        base = (
            (tmp_path / "w1.yaml").read_text()
            if (tmp_path / "w1.yaml").exists()
            else self._spec(tmp_path).raw_text
        )
        bad_post = base.replace(
            "{ control_value_equals: { automation_id: root, text: 'C:\\Temp\\writs-e2e\\writs' } }",
            "{ control_value_equals: { automation_id: '' } }",
        )
        p = tmp_path / "bad-post.yaml"
        p.write_text(bad_post)
        with pytest.raises(JourneySpecError, match="malformed postcondition"):
            load_journey_spec(p)
        bad_surface = base.replace("surface: windows_uia", "surface: windows_fixture")
        p.write_text(bad_surface)
        with pytest.raises(JourneySpecError, match="require surface: windows_uia"):
            load_journey_spec(p)

    def test_env_equals_checked_in_dx_before_act(self, tmp_path: Path, monkeypatch):
        from dx.journey_runner import PsoperatorAdapter

        monkeypatch.delenv("W1_SANDBOX_CHECK", raising=False)
        spec = self._spec(tmp_path)
        p = tmp_path / "w1.yaml"
        p.write_text(
            spec.raw_text.replace(
                "postconditions:\n      - { control_value_equals:",
                "postconditions:\n      - { env_equals: { W1_SANDBOX_CHECK: 'on' } }\n      - { control_value_equals:",
            )
        )
        fake = self._fake_psoperator(tmp_path, r"C:\Temp\writs-e2e\writs")
        result = run_journey(
            load_journey_spec(p), PsoperatorAdapter(str(fake), webview_window_class="Tauri Window")
        )
        assert result.verdict is StepOutcome.NOT_MET
        calls = [
            json.loads(line)
            for line in (tmp_path / "fake-webview-psoperator.log").read_text().splitlines()
        ]
        assert all(c["req"]["op"] == "observe" for c in calls), (
            "mutating act must not run when dx env check fails"
        )

    def test_unchecked_mutating_step_rejected_at_load(self, tmp_path: Path):
        import pytest

        from dx.journey_spec import JourneySpecError, load_journey_spec

        p = tmp_path / "unchecked.yaml"
        p.write_text(
            "version: 2\nid: unchecked\ntitle: Unchecked\nrole_owner: sdet\n"
            "target: {surface: windows_uia}\n"
            "steps:\n  - id: go\n    action: {kind: click_uia, control: {automation_id: go}}\n    risk: T1\n"
        )
        with pytest.raises(
            JourneySpecError, match="must declare at least one mechanical postcondition"
        ):
            load_journey_spec(p)

    def test_control_present_checked_against_observed_controls(self, tmp_path: Path):
        from dx.journey_runner import PsoperatorAdapter

        spec = self._spec(tmp_path)
        p = tmp_path / "w1.yaml"
        p.write_text(
            spec.raw_text
            + "  - id: go\n    action: {kind: click_uia, control: {automation_id: go}}\n    risk: T1\n    postconditions: [{control_present: {automation_id: stop, enabled: true}}]\n"
        )
        loaded = load_journey_spec(p)
        good_fake = self._fake_psoperator(tmp_path, r"C:\Temp\writs-e2e\writs")
        good_fake.write_text(
            good_fake.read_text().replace(
                '"controls": [{"automation_id": "root", "value":',
                '"controls": [{"automation_id": "stop", "enabled": true}, {"automation_id": "root", "value":',
            )
        )
        assert run_journey(
            loaded, PsoperatorAdapter(str(good_fake), webview_window_class="Tauri Window")
        ).passed

        bad_dir = tmp_path / "bad"
        bad_dir.mkdir()
        bad_fake = self._fake_psoperator(bad_dir, r"C:\Temp\writs-e2e\writs")
        result = run_journey(
            loaded, PsoperatorAdapter(str(bad_fake), webview_window_class="Tauri Window")
        )
        assert result.verdict is StepOutcome.NOT_MET
        assert result.steps[-1].postconditions[-1]["kind"] == "control_present"

    @pytest.mark.parametrize(
        ("controls", "spec_cond", "expected_ok"),
        [
            ([{"automation_id": "stop", "enabled": False}], {"automation_id": "stop"}, True),
            (
                [{"automation_id": "stop", "enabled": False}],
                {"automation_id": "stop", "enabled": False},
                True,
            ),
            (
                [{"automation_id": "stop", "enabled": True}],
                {"automation_id": "stop", "enabled": False},
                False,
            ),
            ([{"automation_id": "stop"}], {"automation_id": "stop", "enabled": True}, False),
            (
                [{"automation_id": "stop", "enabled": 1}],
                {"automation_id": "stop", "enabled": True},
                False,
            ),
            (
                [
                    {"automation_id": "stop", "enabled": True},
                    {"automation_id": "stop", "enabled": True},
                ],
                {"automation_id": "stop"},
                False,
            ),
            ([], {"automation_id": "stop"}, False),
        ],
    )
    def test_control_present_edge_cases(self, tmp_path: Path, controls, spec_cond, expected_ok):
        from dx.journey_runner import Observation, _check_expectations
        from dx.journey_spec import _parse_step

        step = _parse_step(
            {
                "id": "go",
                "action": {"kind": "click_uia", "control": {"automation_id": "go"}},
                "risk": "T1",
                "postconditions": [{"control_present": spec_cond}],
            },
            0,
            "windows_uia",
        )
        checks = _check_expectations(step, Observation({"controls": controls}, None))
        assert checks[0]["ok"] is expected_ok

    def test_failing_expect_mapping_yields_not_met(self, tmp_path: Path):
        from dx.journey_runner import Observation, _check_expectations
        from dx.journey_spec import _parse_step

        step = _parse_step(
            {
                "id": "dup",
                "action": {"kind": "fill_uia", "text": "G9999999\nG9999999"},
                "risk": "T1",
                "expect": {"alert_contains": "listed twice"},
            },
            0,
            "windows_fixture",
        )
        checks = _check_expectations(step, Observation({"alert": "ok"}, None))
        assert checks[0]["ok"] is False


def test_run_journey_resume_skips_verified_steps_without_reexecuting(tmp_path: Path):
    from dx.journey_runner import StepOutcome, run_journey

    data = _spec_dict()
    data["steps"] = [
        {"id": "one", "risk": "T0", "action": {"kind": "navigate", "url": "/"}},
        {"id": "two", "risk": "T0", "action": {"kind": "navigate", "url": "/"}},
    ]
    spec = _load(tmp_path, data)

    class _Adapter:
        surface = "web_cdp"
        workspace = None

        def __init__(self):
            self.acted = []

        def observe(self, step):
            return Observation({}, None)

        def act(self, step, obs):
            self.acted.append(step.id)
            return GateResult("approved", "ok")

        def close(self):
            pass

    adapter = _Adapter()
    seen = []
    result = run_journey(spec, adapter, start_index=1, on_step_done=lambda i, s, r: seen.append(i))
    assert result.passed and result.verdict is StepOutcome.MET
    assert adapter.acted == ["two"] and seen == [1]
    assert result.steps[0].gatekeeper["decision"] == "skipped"
