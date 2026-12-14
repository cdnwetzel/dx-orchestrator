"""Closed-loop journey runner behind ``dx verify-gui --journey``.

Each step follows the verify-before/after sandwich:
    observe → check preconditions in code → gate & act once → settle → verify
    postconditions in code → optional VLM checkpoint (RL-007: advisory only).

A mutating step whose response is lost is ``outcome_unknown`` (exit 3), never
blindly resubmitted. A missing observer, unavailable adapter, or settle timeout
is ``no_verdict`` (exit 2), never a silent pass.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import json
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path, PureWindowsPath
from typing import Any, Protocol
from urllib.parse import urljoin

from ._cdp import CdpError, CdpSession
from .cmd_verify import Verdict
from .journey_spec import JourneySpec, JourneyStep

EXIT_MET = 0
EXIT_NOT_MET = 1
EXIT_NO_VERDICT = 2
EXIT_OUTCOME_UNKNOWN = 3


class StepOutcome(Enum):
    MET = "met"
    NOT_MET = "not_met"
    NO_VERDICT = "no_verdict"
    REFUSED = "refused"
    OUTCOME_UNKNOWN = "outcome_unknown"


@dataclass(frozen=True)
class Observation:
    state: dict[str, Any]
    frame_png: bytes | None
    observer: dict[str, Any] | None = None

    @property
    def state_hash(self) -> str:
        canonical = json.dumps(self.state, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @property
    def frame_sha256(self) -> str | None:
        return hashlib.sha256(self.frame_png).hexdigest() if self.frame_png is not None else None


@dataclass(frozen=True)
class GateResult:
    decision: str  # approved | refused | outcome_unknown
    reason_code: str
    approval_ref: str | None = None


@dataclass
class StepRecord:
    index: int
    step_id: str
    action: dict[str, Any]
    risk: str
    locator_rung: str | None
    expected_state_hash: str | None
    pre: dict[str, Any] | None = None
    gatekeeper: dict[str, Any] | None = None
    settle: dict[str, Any] | None = None
    postconditions: list[dict[str, Any]] = field(default_factory=list)
    post: dict[str, Any] | None = None
    vlm: dict[str, Any] | None = None
    outcome: StepOutcome = StepOutcome.NO_VERDICT
    duration_ms: int = 0
    frame_png: bytes | None = None
    pre_state: dict[str, Any] | None = None
    post_state: dict[str, Any] | None = None

    def as_json(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "id": self.step_id,
            "action": self.action,
            "risk": self.risk,
            "locator_rung": self.locator_rung,
            "expected_state_hash": self.expected_state_hash,
            "pre": self.pre,
            "gatekeeper": self.gatekeeper,
            "settle": self.settle,
            "postconditions": self.postconditions,
            "post": self.post,
            "vlm": self.vlm,
            "outcome": self.outcome.value,
            "duration_ms": self.duration_ms,
        }


@dataclass(frozen=True)
class JourneyRunResult:
    passed: bool
    verdict: StepOutcome
    exit_code: int
    steps: tuple[StepRecord, ...]
    vlms: tuple[dict[str, Any], ...]
    text_artifacts: dict[str, str] = field(default_factory=dict)
    binary_artifacts: dict[str, bytes] = field(default_factory=dict)


def _workspace_path(workspace: Path, rel: str, isolation_root: str | None = None) -> Path:
    """Resolve a spec path inside the fixture workspace on either OS.

    Windows-style paths from a spec (``C:\\Temp\\writs-e2e\\share\\a.txt``) are
    stripped of the spec's declared isolation root (or reduced to their final
    component) so a POSIX test host runs the exact same YAML without ``C:\\``.
    """
    if re.match(r"^[A-Za-z]:[\\/]", rel) or rel.startswith("\\"):
        rel_parts = [p for p in PureWindowsPath(rel).parts[1:] if p not in (":", "\\", "/")]
        anchor = PureWindowsPath(isolation_root).name if isolation_root else None
        if anchor and anchor in rel_parts:
            idx = len(rel_parts) - 1 - rel_parts[::-1].index(anchor)
            rel_parts = rel_parts[idx + 1 :]
        else:
            rel_parts = rel_parts[-1:]
        if not rel_parts:
            raise ValueError(f"path names the isolation root itself: {rel!r}")
        rel = str(Path(*rel_parts))
    candidate = (workspace / rel).resolve()
    if not candidate.is_relative_to(workspace.resolve()):
        raise ValueError(f"path escapes fixture workspace: {rel!r}")
    return candidate


class JourneyAdapter(Protocol):
    surface: str
    workspace: Path | None

    def observe(self, step: JourneyStep) -> Observation: ...

    def act(self, step: JourneyStep, obs: Observation) -> GateResult: ...

    def close(self) -> None: ...


class VlmJudge(Protocol):
    def __call__(self, png: bytes, prompt: str) -> tuple[Verdict, str]: ...


def _canonical_sha(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _check_expectations(
    step: JourneyStep,
    obs: Observation,
    workspace: Path | None = None,
    isolation_root: str | None = None,
) -> list[dict[str, Any]]:
    """Evaluate every mechanical postcondition in code; never ask a model."""
    checks: list[dict[str, Any]] = []
    state = obs.state
    raw_fields = state.get("fields")
    fields: dict[str, Any] = raw_fields if isinstance(raw_fields, dict) else {}

    for key, expected in step.expect_state.items():
        if key.endswith("_contains") and key[:-9] in state:
            actual = state.get(key[:-9])
            ok = isinstance(actual, str) and expected in actual
            checks.append({"kind": key, "expected": expected, "actual": actual, "ok": ok})
        elif key.endswith("_equals") and key[:-7] in fields:
            actual = fields.get(key[:-7])
            checks.append(
                {"kind": key, "expected": expected, "actual": actual, "ok": actual == expected}
            )
        else:
            actual = state.get(key)
            checks.append(
                {"kind": key, "expected": expected, "actual": actual, "ok": actual == expected}
            )

    for selector, expected in step.expect_fields.items():
        actual = fields.get(selector)
        checks.append(
            {
                "kind": "field_equals",
                "field": selector,
                "expected": expected,
                "actual": actual,
                "ok": actual == expected,
            }
        )

    for key, expected in step.expect.items():
        actual = state.get(key)
        if key.endswith("_contains") and key[:-9] in state:
            base = state.get(key[:-9])
            ok = isinstance(base, str) and str(expected) in base
            checks.append({"kind": key, "expected": expected, "actual": base, "ok": ok})
        elif key.endswith("_from") and isinstance(actual, str):
            checks.append({"kind": key, "expected": expected, "actual": actual, "ok": True})
        else:
            checks.append(
                {"kind": key, "expected": expected, "actual": actual, "ok": actual == expected}
            )

    for rel in step.expect_files:
        try:
            exists = (
                _workspace_path(workspace, rel, isolation_root).is_file()
                if workspace is not None
                else False
            )
        except ValueError:
            exists = False
        checks.append({"kind": "file_exists", "path": rel, "ok": exists})

    if step.expect_log_row is not None:
        checks.extend(_check_log_row(step.expect_log_row, workspace, isolation_root))

    for cond in step.postconditions:
        if cond.get("no_browser_launched") is True:
            launched = state.get("browser_launched")
            checks.append(
                {
                    "kind": "no_browser_launched",
                    "ok": "browser_launched" in state and launched is False,
                }
            )
        elif "control_value_equals" in cond:
            spec = cond["control_value_equals"]
            aid = spec.get("automation_id") if isinstance(spec, dict) else None
            expected = spec.get("text") if isinstance(spec, dict) else None
            valid_spec = isinstance(aid, str) and bool(aid) and isinstance(expected, str)
            raw_controls = state.get("controls")
            matches = [
                c
                for c in (raw_controls if isinstance(raw_controls, list) else [])
                if valid_spec and isinstance(c, dict) and c.get("automation_id") == aid
            ]
            actual = matches[0].get("value") if len(matches) == 1 else None
            checks.append(
                {
                    "kind": "control_value_equals",
                    "automation_id": aid,
                    "expected": expected,
                    "actual": actual,
                    "ok": valid_spec and len(matches) == 1 and actual == expected,
                }
            )
        elif "control_present" in cond:
            spec = cond["control_present"]
            aid = spec.get("automation_id") if isinstance(spec, dict) else None
            want_enabled = spec.get("enabled") if isinstance(spec, dict) else None
            valid_spec = (
                isinstance(aid, str)
                and bool(aid)
                and (want_enabled is None or type(want_enabled) is bool)
            )
            raw_controls = state.get("controls")
            matches = [
                c
                for c in (raw_controls if isinstance(raw_controls, list) else [])
                if valid_spec and isinstance(c, dict) and c.get("automation_id") == aid
            ]
            actual_enabled = matches[0].get("enabled") if len(matches) == 1 else None
            checks.append(
                {
                    "kind": "control_present",
                    "automation_id": aid,
                    "expected_enabled": want_enabled,
                    "actual_enabled": actual_enabled,
                    "ok": valid_spec
                    and len(matches) == 1
                    and (
                        want_enabled is None
                        or (type(actual_enabled) is bool and actual_enabled is want_enabled)
                    ),
                }
            )
        elif "env_equals" in cond:
            checks.extend(_env_equals_checks(cond["env_equals"]))
        else:
            checks.append({"kind": "unknown_postcondition", "ok": False, "keys": sorted(cond)})
    return checks


def _env_equals_checks(mapping: Any) -> list[dict[str, Any]]:
    import os

    if not isinstance(mapping, dict) or not mapping:
        return [{"kind": "env_equals", "ok": False}]
    return [
        {
            "kind": "env_equals",
            "name": k,
            "ok": isinstance(k, str) and bool(k) and isinstance(v, str) and os.environ.get(k) == v,
        }
        for k, v in mapping.items()
    ]


def _check_log_row(
    spec: dict[str, Any], workspace: Path | None, isolation_root: str | None = None
) -> list[dict[str, Any]]:
    rel = spec.get("file")
    if not isinstance(rel, str) or workspace is None:
        return [{"kind": "log_row", "ok": False, "detail": "missing log file or workspace"}]
    try:
        path = _workspace_path(workspace, rel, isolation_root)
    except ValueError:
        return [{"kind": "log_row", "path": rel, "ok": False, "detail": "path escapes workspace"}]
    if not path.is_file():
        return [{"kind": "log_row", "path": rel, "ok": False, "detail": "log file not found"}]
    with path.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    forbidden = spec.get("forbidden_columns") or []
    matched = [
        r
        for r in rows
        if all(
            str(r.get(k, "")) == str(v)
            for k, v in spec.items()
            if k not in ("file", "forbidden_columns")
        )
    ]
    leaked = sorted({col for r in rows for col in forbidden if r.get(col)})
    return [
        {"kind": "log_row_match", "path": rel, "ok": bool(matched)},
        {"kind": "log_forbidden_columns", "columns": forbidden, "ok": not leaked},
    ]


class FixtureAdapter:
    """Deterministic offline adapter for ``windows_fixture`` journeys.

    Models the workspace filesystem and a download watcher without launching a
    browser or touching any live court portal (Journey W1).
    """

    surface = "windows_fixture"

    def __init__(
        self, root: Path, fixtures_dir: Path | None = None, isolation_root: str | None = None
    ) -> None:
        self.root = root
        self.workspace: Path | None = root
        self.isolation_root = isolation_root
        self.fixtures_dir = fixtures_dir
        self.state: dict[str, Any] = {"filed": False, "browser_launched": False}
        self.filed_count = 0

    def _resolve_fixture(self, name: str) -> Path | None:
        if self.fixtures_dir is None:
            return None
        candidate = (self.fixtures_dir / name).resolve()
        return (
            candidate
            if candidate.is_file() and candidate.is_relative_to(self.fixtures_dir.resolve())
            else None
        )

    def observe(self, step: JourneyStep) -> Observation:
        return Observation(state=dict(self.state), frame_png=None)

    def act(self, step: JourneyStep, obs: Observation) -> GateResult:
        if step.risk == "T3":
            return GateResult("refused", "t3_hard_block")
        kind = step.action.get("kind")
        if kind == "prepare_fixture_workspace":
            (self.root / "share").mkdir(parents=True, exist_ok=True)
            (self.root / "Downloads").mkdir(parents=True, exist_ok=True)
            (self.root / "writs").mkdir(parents=True, exist_ok=True)
            for filename in ("writs-today.txt", "cls-dockets.txt"):
                (self.root / "share" / filename).write_text(
                    "G2600600 MER-DC-004505-26\n", encoding="utf-8"
                )
            self.state["workspace_ready"] = True
            return GateResult("approved", "fixture_workspace")
        if kind == "fill_uia":
            text = str(step.action.get("text", ""))
            lines = [ln.strip() for ln in re.split(r"[\r\n`]+", text) if ln.strip()]
            if len(lines) != len(set(lines)):
                self.state["alert"] = "listed twice"
                return GateResult("approved", "fixture_duplicate_refused")
            self.state["list_loaded"] = True
            return GateResult("approved", "fixture_fill")
        if kind == "click_uia":
            if self.state.get("filed_count"):
                self.state["action_label"] = "NO CHANGE / already filed"
                self.state["overwrite_count"] = 0
            else:
                self.state["action_label"] = "Go"
            return GateResult("approved", "fixture_click")
        if kind == "drop_download_fixture":
            src = self._resolve_fixture(str(step.action.get("source", "")))
            if src is None:
                return GateResult("refused", "fixture_missing")
            downloads = self.root / "Downloads"
            downloads.mkdir(parents=True, exist_ok=True)
            if step.action.get("as_partial"):
                partial = downloads / f"{src.name}.crdownload"
                partial.write_bytes(src.read_bytes()[: max(1, len(src.read_bytes()) // 2)])
                self.state["filed"] = False
                return GateResult("approved", "fixture_partial_download")
            target = downloads / src.name
            shutil.copyfile(src, target)
            if "wrong" in src.name:
                self.state["filed"] = False
                self.state["left_in_downloads"] = True
                return GateResult("approved", "fixture_wrong_docket_left")
            out_dir = self.root / "writs" / "G2600600"
            out_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, out_dir / "G2600600_writ.pdf")
            with (self.root / "njcourts-writs-log.csv").open(
                "a", encoding="utf-8", newline=""
            ) as fh:
                writer = csv.DictWriter(fh, fieldnames=["fileno", "docket"])
                if fh.tell() == 0:
                    writer.writeheader()
                writer.writerow({"fileno": "G2600600", "docket": "MER-DC-004505-26"})
            self.filed_count += 1
            self.state["filed_count"] = self.filed_count
            self.state["filed"] = True
            return GateResult("approved", "fixture_filed")
        return GateResult("refused", f"unsupported_fixture_action:{kind}")

    def close(self) -> None:
        return None


class CdpAdapter:
    """Drives ``web_cdp`` journeys with all mutations routed through PSOperator's gatekeeper.

    Read-only navigation and screenshots use loopback CDP directly (guarded by
    the A9 origin allowlist when a transport probe is attached). Mutating steps
    (``click``, ``fill_form``, ``press_key``, ``download``) resolve semantic
    ``role`` + ``name`` locators against the signed DOM elements returned by
    ``psoperator journey-step --browser-cdp-port`` and never fall back to
    in-process CDP mutation.
    """

    surface = "web_cdp"
    workspace: Path | None = None

    def __init__(
        self,
        cdp: CdpSession,
        spec: JourneySpec,
        timeout_s: float,
        *,
        psoperator_bin: str | None = None,
        cdp_port: int = 9222,
        runner: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self._cdp = cdp
        self._spec = spec
        self._timeout_s = timeout_s
        self._psoperator_bin = psoperator_bin
        self._cdp_port = cdp_port
        self._runner = runner or self._subprocess_runner
        self._allowed_origins = self._probe_origins(spec)
        self._expires_at = (
            float(spec.target.transport_probe["probed_at"]) + float(spec.target.transport_probe["ttl_days"]) * 86_400
            if spec.target.transport_probe
            else None
        )
        self._mutated = False

    @staticmethod
    def _probe_origins(spec: JourneySpec) -> frozenset[str]:
        from .journey_spec import canonical_web_origin

        probe = spec.target.transport_probe
        if probe is None:
            assert spec.target.base_url is not None
            return frozenset((canonical_web_origin(spec.target.base_url),))
        return frozenset((probe["origin"], *(probe.get("allowed_origins") or [])))

    def _check_origin(self, url: str) -> str | None:
        from .journey_spec import JourneySpecError, canonical_web_origin

        if self._expires_at is not None and time.time() > self._expires_at:
            return "transport_probe_expired"
        try:
            origin = canonical_web_origin(url)
        except JourneySpecError as exc:
            return f"invalid_origin:{exc}"
        if origin not in self._allowed_origins:
            return f"origin_outside_allowlist:{origin}"
        return None

    def _subprocess_runner(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._psoperator_bin is None:
            return {
                "decision": "refused",
                "reason_code": "psoperator_required_for_web_cdp_mutation",
            }
        cmd = [
            self._psoperator_bin,
            "journey-step",
            "--request",
            json.dumps(payload),
            "--browser-cdp-port",
            str(self._cdp_port),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=self._timeout_s)
        except subprocess.TimeoutExpired:
            return {
                "decision": "outcome_unknown",
                "reason_code": f"psoperator_timeout:{self._timeout_s}s",
            }
        except OSError as exc:
            return {
                "decision": "refused",
                "reason_code": f"psoperator_unavailable:{type(exc).__name__}",
            }
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            return {
                "decision": "outcome_unknown",
                "reason_code": f"psoperator_non_json_exit_{proc.returncode}",
            }
        return (
            data
            if isinstance(data, dict)
            else {"decision": "refused", "reason_code": "psoperator_non_object_reply"}
        )

    def observe(self, step: JourneyStep) -> Observation:
        state: dict[str, Any] = {}
        if self._spec.state_script:
            value = self._cdp.evaluate(f"({self._spec.state_script})()")
            state = dict(value) if isinstance(value, dict) else {"value": value}
        state["url"] = self._cdp.evaluate("location.href")
        if self._psoperator_bin is not None:
            reply = self._runner({"op": "observe"})
            if "state" not in reply and (
                "error" in reply or reply.get("decision") in ("refused", "outcome_unknown")
            ):
                raise CdpError(f"psoperator browser observe failed: {reply.get('error') or reply.get('reason_code')}")
            obs_state = reply.get("state")
            if isinstance(obs_state, dict):
                state["elements"] = obs_state.get("elements", [])
                state["frame_id"] = obs_state.get("frame_id")
            state["observer_frame_hash"] = (reply.get("observer") or {}).get("frame_hash")
            return Observation(
                state=state, frame_png=self._cdp.screenshot_png(), observer=reply.get("observer")
            )
        return Observation(state=state, frame_png=self._cdp.screenshot_png())

    def _find_element(self, obs: Observation, role: str, name: str) -> str | None:
        matches = [
            e["id"]
            for e in obs.state.get("elements", [])
            if isinstance(e, dict)
            and e.get("role") == role
            and e.get("label") in (f"{role}: {name}", f"{role}(password): {name}")
        ]
        return matches[0] if len(matches) == 1 else None

    def _gate_call(self, obs: Observation, action: dict[str, Any]) -> GateResult:
        frame_id = obs.state.get("frame_id")
        frame_hash = obs.state.get("observer_frame_hash")
        if type(frame_id) is not int or not isinstance(frame_hash, str):
            return GateResult("refused", "missing_observer_frame_evidence")
        reply = self._runner(
            {
                "op": "act",
                "action": action,
                "expected_frame_id": frame_id,
                "expected_frame_hash": frame_hash,
                "postconditions": [{"kind": "frame_changed"}],
            }
        )
        decision = str(reply.get("decision", "refused"))
        if decision not in ("approved", "refused", "outcome_unknown"):
            decision = "refused"
        if decision != "refused":
            self._mutated = True
        seq = reply.get("audit_seq")
        valid_seq = type(seq) is int and seq >= 1
        return GateResult(
            decision=decision,
            reason_code=str(reply.get("reason_code", "unknown")),
            approval_ref=f"psoperator:audit:{seq}" if valid_seq else None,
        )

    def act(self, step: JourneyStep, obs: Observation) -> GateResult:
        if step.risk == "T3" or step.action.get("kind") == "upload":
            return GateResult("refused", "t3_hard_block")
        kind = step.action.get("kind")
        try:
            if kind == "navigate":
                assert self._spec.target.base_url is not None
                url = urljoin(self._spec.target.base_url, str(step.action.get("url", "/")))
                refusal = self._check_origin(url)
                if refusal:
                    return GateResult("refused", refusal)
                self._cdp.navigate(url)
                return GateResult("approved", "t0_navigation")
            if kind == "wait_for":
                return GateResult("approved", "t0_wait")
            if self._psoperator_bin is None:
                return GateResult("refused", "psoperator_required_for_web_cdp_mutation")
            live_url = obs.state.get("url")
            if not isinstance(live_url, str) or not live_url:
                return GateResult("outcome_unknown" if self._mutated else "refused", "missing_live_origin")
            refusal = self._check_origin(live_url)
            if refusal:
                if self._mutated:
                    return GateResult("outcome_unknown", refusal)
                return GateResult("refused", refusal)
            if kind == "fill_form":
                last_ref: str | None = None
                for index, fdef in enumerate(step.action["fields"]):
                    if index > 0:
                        obs = self.observe(step)
                        mid_url = obs.state.get("url")
                        mid_refusal = self._check_origin(mid_url) if isinstance(mid_url, str) and mid_url else "missing_live_origin"
                        if mid_refusal:
                            return GateResult("outcome_unknown", mid_refusal)
                    role, name, value = fdef["role"], fdef["name"], fdef["value"]
                    element_id = self._find_element(obs, role, name)
                    if element_id is None:
                        if index > 0:
                            return GateResult("outcome_unknown", f"partial_form_fill_missing:{role}:{name}")
                        return GateResult("refused", f"field_not_found:{role}:{name}")
                    result = self._gate_call(
                        obs, {"kind": "type", "target_element_id": element_id, "text": value}
                    )
                    if result.decision != "approved":
                        if index > 0 and result.decision == "refused":
                            return GateResult("outcome_unknown", f"partial_form_fill:{result.reason_code}")
                        return result
                    last_ref = result.approval_ref
                self._mutated = True
                return GateResult("approved", "psoperator_t2_form_fill", approval_ref=last_ref)
            if kind in ("click", "download"):
                role, name = str(step.action.get("role", "button")), str(step.action["name"])
                element_id = self._find_element(obs, role, name)
                if element_id is None:
                    return GateResult("refused", f"element_not_found:{role}:{name}")
                return self._gate_call(obs, {"kind": "click", "target_element_id": element_id})
            if kind == "press_key":
                element_id = (
                    self._find_element(
                        obs, str(step.action.get("role", "textbox")), str(step.action["name"])
                    )
                    if "name" in step.action
                    else None
                )
                if element_id is None:
                    return GateResult("refused", "press_key_requires_semantic_target")
                return self._gate_call(
                    obs,
                    {
                        "kind": "key",
                        "target_element_id": element_id,
                        "keys": [str(step.action.get("key", "Enter"))],
                    },
                )
        except CdpError as exc:
            return GateResult("outcome_unknown", f"cdp_transport_error:{exc}")
        return GateResult("refused", f"unsupported_action:{kind}")

    def close(self) -> None:
        self._cdp.close()


class PsoperatorAdapter:
    """Bridges ``windows_uia`` steps to the ``psoperator`` service loop (R-306).

    Each step is a separate, bounded subprocess call carrying the observed
    element binding; the gatekeeper inside psoperator decides admission. A
    missing or unconfigured psoperator fails closed as ``no_verdict``.
    """

    surface = "windows_uia"
    workspace: Path | None = None

    def __init__(
        self,
        executable: str = "psoperator",
        timeout_s: float = 30.0,
        *,
        webview_window_class: str | None = None,
    ) -> None:
        self._executable = executable
        self._timeout_s = timeout_s
        self._webview_window_class = webview_window_class

    def _call(self, payload: dict[str, Any], *, mutating: bool = False) -> dict[str, Any]:
        cmd = [self._executable, "journey-step", "--request", json.dumps(payload)]
        if self._webview_window_class is not None:
            cmd += ["--webview-window-class", self._webview_window_class]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self._timeout_s,
            )
        except subprocess.TimeoutExpired as exc:
            if mutating:
                return {
                    "decision": "outcome_unknown",
                    "reason_code": f"psoperator_timeout:{self._timeout_s}s",
                }
            raise CdpError(f"psoperator unavailable: {exc}") from exc
        except OSError as exc:
            if mutating:
                return {
                    "decision": "outcome_unknown",
                    "reason_code": f"psoperator_lost:{type(exc).__name__}",
                }
            raise CdpError(f"psoperator unavailable: {exc}") from exc
        try:
            data = json.loads(proc.stdout)
        except ValueError as exc:
            if mutating:
                return {
                    "decision": "outcome_unknown",
                    "reason_code": f"psoperator_non_json_exit_{proc.returncode}",
                }
            raise CdpError(f"psoperator returned non-JSON output (exit {proc.returncode})") from exc
        if not isinstance(data, dict):
            if mutating:
                return {"decision": "outcome_unknown", "reason_code": "psoperator_non_object_reply"}
            raise CdpError("psoperator returned a non-object reply")
        return data

    def observe(self, step: JourneyStep) -> Observation:
        reply = self._call({"op": "observe"})
        state = reply.get("state")
        png_b64 = reply.get("frame_png_b64")
        return Observation(
            state=dict(state) if isinstance(state, dict) else {},
            frame_png=base64.b64decode(png_b64) if isinstance(png_b64, str) else None,
            observer=reply.get("observer") if isinstance(reply.get("observer"), dict) else None,
        )

    def act(self, step: JourneyStep, obs: Observation) -> GateResult:
        if step.risk == "T3":
            return GateResult("refused", "t3_hard_block")
        obs_frame_id = obs.state.get("frame_id")
        obs_hash = (obs.observer or {}).get("frame_hash")
        if obs_frame_id is None or not obs_hash:
            return GateResult("refused", "missing_observer_frame_evidence")
        payload: dict[str, Any] = {
            "op": "act",
            "action": step.action,
            "risk": step.risk,
            "expected_state_hash": obs.state_hash,
            "expected_frame_id": obs_frame_id,
            "expected_frame_hash": obs_hash,
        }
        if self._webview_window_class is not None:
            hwnd = obs.state.get("window_handle")
            if type(hwnd) is not int:
                return GateResult("refused", "missing_window_handle")
            payload["expected_window_handle"] = hwnd
            payload["postconditions"] = list(step.postconditions)
        reply = self._call(payload, mutating=True)
        decision = str(reply.get("decision", "refused"))
        if decision not in ("approved", "refused", "outcome_unknown"):
            decision = "refused"
        return GateResult(
            decision=decision,
            reason_code=str(reply.get("reason_code", "unknown")),
            approval_ref=reply.get("approval_ref")
            if isinstance(reply.get("approval_ref"), str)
            else None,
        )

    def close(self) -> None:
        return None


def _locator_rung(action: dict[str, Any]) -> str | None:
    kind = action.get("kind")
    if kind in (
        "navigate",
        "wait_for",
        "prepare_fixture_workspace",
        "drop_download_fixture",
        "assert_env",
    ):
        return "L0"
    if kind in ("click", "click_uia", "fill_uia") and (
        action.get("role") or action.get("automation_id") or action.get("control")
    ):
        return "L1"
    if kind in ("fill_form", "fill_uia", "press_key"):
        return "L1"
    return None


def _snapshot_json(
    obs: Observation, step_dir: str, binary: dict[str, bytes], frame_name: str
) -> dict[str, Any]:
    if obs.frame_png is not None:
        binary[f"{step_dir}/{frame_name}"] = obs.frame_png
    return {
        "frame_sha256": obs.frame_sha256,
        "state_sha256": obs.state_hash,
        "observer": obs.observer,
    }


def _evaluate_settle(
    adapter: JourneyAdapter, step: JourneyStep, timeout_s: float
) -> tuple[Observation | None, dict[str, Any]]:
    settle = step.settle
    if settle is None:
        return adapter.observe(step), {"matched": True, "elapsed_ms": 0, "timed_out": False}
    deadline = time.monotonic() + min(float(settle.timeout_s), timeout_s)
    started = time.monotonic()
    last: Observation | None = None
    while time.monotonic() <= deadline:
        last = adapter.observe(step)
        if _settle_predicate_holds(settle.predicate, last.state):
            quiet_s = settle.quiet_ms / 1000.0
            if quiet_s:
                time.sleep(min(quiet_s, max(0.0, deadline - time.monotonic())))
            after = adapter.observe(step)
            if _settle_predicate_holds(settle.predicate, after.state):
                return after, {
                    "matched": True,
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                    "timed_out": False,
                }
        time.sleep(0.05)
    return last, {
        "matched": False,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "timed_out": True,
    }


def _settle_predicate_holds(predicate: str, state: dict[str, Any]) -> bool:
    """Evaluate the small declarative settle grammar without eval()."""
    if predicate.endswith("!= null"):
        key = predicate[:-8].strip()
        return state.get(key) is not None
    match = re.fullmatch(r"(\w+)\s*==\s*['\"](.*)['\"]", predicate.strip())
    if match:
        return str(state.get(match.group(1))) == match.group(2)
    match = re.fullmatch(r"(\w+)\s*!=\s*['\"](.*)['\"]", predicate.strip())
    if match:
        return str(state.get(match.group(1))) != match.group(2)
    return bool(state.get(predicate.strip()))


def _preconditions_hold(
    step: JourneyStep, obs: Observation, workspace: Path | None
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    raw_fields = obs.state.get("fields")
    fields: dict[str, Any] = raw_fields if isinstance(raw_fields, dict) else {}
    for cond in step.preconditions:
        if "field_equals" in cond:
            expected = cond["field_equals"]
            ok = isinstance(expected, dict) and all(fields.get(k) == v for k, v in expected.items())
            checks.append({"kind": "pre_field_equals", "expected": expected, "ok": ok})
        elif "env_equals" in cond:
            checks.extend(_env_equals_checks(cond["env_equals"]))
        elif "file_exists" in cond:
            rel = cond["file_exists"]
            checks.append(
                {
                    "kind": "pre_file_exists",
                    "path": rel,
                    "ok": workspace is not None and (workspace / str(rel)).is_file(),
                }
            )
        else:
            checks.append({"kind": "pre_unknown", "ok": False})
    return checks


def _overall_verdict(steps: list[StepRecord]) -> StepOutcome:
    outcomes = [s.outcome for s in steps]
    if StepOutcome.OUTCOME_UNKNOWN in outcomes:
        return StepOutcome.OUTCOME_UNKNOWN
    if StepOutcome.REFUSED in outcomes:
        return StepOutcome.REFUSED
    if StepOutcome.NOT_MET in outcomes:
        return StepOutcome.NOT_MET
    if StepOutcome.NO_VERDICT in outcomes:
        return StepOutcome.NO_VERDICT
    return StepOutcome.MET


def exit_code_for(verdict: StepOutcome) -> int:
    return {
        StepOutcome.MET: EXIT_MET,
        StepOutcome.NOT_MET: EXIT_NOT_MET,
        StepOutcome.REFUSED: EXIT_NOT_MET,
        StepOutcome.NO_VERDICT: EXIT_NO_VERDICT,
        StepOutcome.OUTCOME_UNKNOWN: EXIT_OUTCOME_UNKNOWN,
    }[verdict]


def run_journey(
    spec: JourneySpec,
    adapter: JourneyAdapter,
    *,
    workspace: Path | None = None,
    vlm_judge: VlmJudge | None = None,
    start_index: int = 0,
    on_before_act: Callable[[int, JourneyStep], None] | None = None,
    on_step_done: Callable[[int, JourneyStep, StepRecord], None] | None = None,
) -> JourneyRunResult:
    """Execute a loaded journey step by step; stop at the first failed step.

    ``start_index`` skips A10-verified steps on an explicit resume (never
    re-observing or re-executing them); ``on_step_done`` fires after each
    executed step's outcome is known so the checkpoint store can commit it.
    """
    ws = workspace if workspace is not None else getattr(adapter, "workspace", None)
    isolation = getattr(adapter, "isolation_root", None)
    records: list[StepRecord] = []
    vlms: list[dict[str, Any]] = []
    binary_artifacts: dict[str, bytes] = {}
    consecutive_vlm_failures = 0
    circuit_open = False
    try:
        for index, step in enumerate(spec.steps):
            started = time.monotonic()
            if index < start_index:
                records.append(
                    StepRecord(
                        index=index,
                        step_id=step.id,
                        action=dict(step.action),
                        risk=step.risk,
                        locator_rung=_locator_rung(step.action),
                        expected_state_hash=None,
                        outcome=StepOutcome.MET,
                        gatekeeper={"decision": "skipped", "reason_code": "verified_prior_checkpoint"},
                    )
                )
                continue
            rec = StepRecord(
                index=index,
                step_id=step.id,
                action=dict(step.action),
                risk=step.risk,
                locator_rung=_locator_rung(step.action),
                expected_state_hash=None,
            )
            records.append(rec)
            try:
                pre = adapter.observe(step)
            except CdpError as exc:
                # Never continue a UI journey blind: losing perception stops the run.
                rec.outcome = StepOutcome.NO_VERDICT
                rec.gatekeeper = {"decision": "refused", "reason_code": str(exc)}
                break

            rec.pre_state = pre.state
            step_dir = f"steps/{index:03d}-{step.id}"
            rec.pre = _snapshot_json(pre, step_dir, binary_artifacts, "pre-frame.png")
            rec.expected_state_hash = pre.state_hash

            pre_checks = _preconditions_hold(step, pre, ws)
            pre_checks += [
                check
                for cond in step.postconditions
                if "env_equals" in cond
                for check in _env_equals_checks(cond["env_equals"])
            ]
            if pre_checks and not all(c["ok"] for c in pre_checks):
                rec.postconditions = pre_checks
                rec.outcome = StepOutcome.NOT_MET
                rec.duration_ms = int((time.monotonic() - started) * 1000)
                break

            if on_before_act is not None:
                on_before_act(index, step)
            gate = adapter.act(step, pre)
            rec.gatekeeper = {
                "decision": gate.decision,
                "reason_code": gate.reason_code,
                "approval_ref": gate.approval_ref,
            }
            if gate.decision != "approved":
                rec.outcome = StepOutcome(
                    gate.decision if gate.decision in StepOutcome._value2member_map_ else "refused"
                )
                if on_step_done is not None:
                    on_step_done(index, step, rec)
                rec.duration_ms = int((time.monotonic() - started) * 1000)
                break

            post, settle_info = _evaluate_settle(adapter, step, spec.budgets.step_timeout_s)
            rec.settle = settle_info
            if post is None or not settle_info["matched"]:
                rec.outcome = StepOutcome.NO_VERDICT
                if on_step_done is not None:
                    on_step_done(index, step, rec)
                rec.duration_ms = int((time.monotonic() - started) * 1000)
                break

            rec.post_state = post.state
            rec.post = _snapshot_json(post, step_dir, binary_artifacts, "post-frame.png")
            if post.frame_png is not None:
                rec.frame_png = post.frame_png
            rec.postconditions = _check_expectations(step, post, ws, isolation)
            if not all(c["ok"] for c in rec.postconditions):
                rec.outcome = StepOutcome.NOT_MET
                if on_step_done is not None:
                    on_step_done(index, step, rec)
                rec.duration_ms = int((time.monotonic() - started) * 1000)
                break

            if step.vlm_checkpoint is not None:
                # RL-007: VLM checkpoints are recorded as advisory evidence only.
                # They never flip a mechanically green step to not_met/no_verdict;
                # only the circuit breaker tracks repeated no_verdict failures.
                if circuit_open:
                    rec.vlm = {"verdict": "no_verdict", "reason": "system2_circuit_open"}
                elif vlm_judge is None or post.frame_png is None:
                    rec.vlm = {"verdict": "no_verdict", "reason": "no VLM configured or no frame"}
                else:
                    v_verdict, raw_reply = vlm_judge(post.frame_png, step.vlm_checkpoint.prompt)
                    rec.vlm = {"verdict": v_verdict.value, "raw_reply": raw_reply}
                    vlms.append(
                        {"step": step.id, "verdict": v_verdict.value, "raw_reply": raw_reply}
                    )
                    if v_verdict is Verdict.NO_VERDICT:
                        consecutive_vlm_failures += 1
                        if (
                            consecutive_vlm_failures
                            >= spec.budgets.system2_max_consecutive_failures
                        ):
                            circuit_open = True

            rec.outcome = StepOutcome.MET
            if rec.vlm is None or rec.vlm.get("verdict") == "met":
                consecutive_vlm_failures = 0
            if on_step_done is not None:
                on_step_done(index, step, rec)
            if rec.outcome is not StepOutcome.MET:
                rec.duration_ms = int((time.monotonic() - started) * 1000)
                break
            rec.duration_ms = int((time.monotonic() - started) * 1000)
    finally:
        adapter.close()

    verdict = _overall_verdict(records)
    text_artifacts: dict[str, str] = {}
    for index, rec in enumerate(records):
        step_dir = f"steps/{index:03d}-{rec.step_id}"
        if rec.pre_state is not None:
            text_artifacts[f"{step_dir}/pre-state.json"] = json.dumps(
                rec.pre_state, indent=2, sort_keys=True, default=str
            )
        if rec.post_state is not None:
            text_artifacts[f"{step_dir}/post-state.json"] = json.dumps(
                rec.post_state, indent=2, sort_keys=True, default=str
            )
        text_artifacts[f"{step_dir}/step.json"] = json.dumps(
            rec.as_json(), indent=2, sort_keys=True, default=str
        )
    if vlms:
        text_artifacts["vlms.jsonl"] = "".join(json.dumps(v, sort_keys=True) + "\n" for v in vlms)
    return JourneyRunResult(
        passed=verdict is StepOutcome.MET,
        verdict=verdict,
        exit_code=exit_code_for(verdict),
        steps=tuple(records),
        vlms=tuple(vlms),
        text_artifacts=text_artifacts,
        binary_artifacts=binary_artifacts,
    )
