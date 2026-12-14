"""Strict loader for ``version: 2`` GUI journey specifications.

A journey file is a behavioral contract: ordered steps, each with an action, a
risk tier, and mechanical postconditions. Like ``psbrowse``'s config loader,
unknown keys are a load error rather than a silent skip — a misspelled
``expect_state`` must never degrade into a step that checks nothing.

There are deliberately no host defaults here: a ``web_cdp`` target without an
explicit ``base_url`` is refused at load time, before any browser or observer
is touched.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

SUPPORTED_VERSION = 2
SURFACES = ("web_cdp", "windows_uia", "windows_fixture")
RISK_TIERS = ("T0", "T1", "T2", "T3")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_PROBE_VERDICTS = frozenset({"api-exists", "assisted-only", "headed-ok", "headless-ok"})

_ACTION_KINDS: dict[str, frozenset[str]] = {
    "web_cdp": frozenset(
        {"navigate", "click", "fill_form", "press_key", "wait_for", "download", "upload"}
    ),
    "windows_uia": frozenset({"click_uia", "fill_uia", "press_key", "wait_for", "assert_env"}),
    "windows_fixture": frozenset(
        {
            "prepare_fixture_workspace",
            "drop_download_fixture",
            "click_uia",
            "fill_uia",
            "press_key",
            "wait_for",
        }
    ),
}
_MUTATING_KINDS = frozenset(
    {
        "click",
        "fill_form",
        "press_key",
        "download",
        "upload",
        "click_uia",
        "fill_uia",
        "drop_download_fixture",
    }
)
_IDEMPOTENCY_MODES = frozenset({"verify_before_resubmit"})


class JourneySpecError(ValueError):
    """A journey file could not be loaded or failed validation."""


@dataclass(frozen=True)
class SettleSpec:
    predicate: str
    quiet_ms: int
    timeout_s: int


@dataclass(frozen=True)
class VlmCheckpoint:
    prompt: str
    consensus: bool


@dataclass(frozen=True)
class IdempotencySpec:
    mode: str
    unique_key: str | None


@dataclass(frozen=True)
class JourneyTarget:
    surface: str
    base_url: str | None
    viewport: tuple[int, int] | None
    observer_attestation: str
    options: dict[str, Any]
    transport_probe_sha256: str | None = None
    transport_probe: dict[str, Any] | None = None


@dataclass(frozen=True)
class JourneyStep:
    id: str
    action: dict[str, Any]
    risk: str
    preconditions: tuple[dict[str, Any], ...]
    expect_state: dict[str, Any]
    expect_fields: dict[str, str]
    expect_files: tuple[str, ...]
    expect_log_row: dict[str, Any] | None
    expect: dict[str, Any]
    postconditions: tuple[dict[str, Any], ...]
    settle: SettleSpec | None
    vlm_checkpoint: VlmCheckpoint | None
    idempotency: IdempotencySpec | None


@dataclass(frozen=True)
class Budgets:
    max_steps: int
    step_timeout_s: int
    vlms_max: int
    system2_max_consecutive_failures: int
    system2_open_ticks: int


@dataclass(frozen=True)
class MismatchPolicy:
    resnapshot: bool
    max_retries: int
    fail_closed: bool


@dataclass(frozen=True)
class JourneySpec:
    path: Path
    journey_id: str
    title: str
    role_owner: str
    require_approval_tier: str | None
    target: JourneyTarget
    state_script: str | None
    steps: tuple[JourneyStep, ...]
    budgets: Budgets
    on_mismatch: MismatchPolicy
    fixtures: dict[str, Any]
    raw_text: str
    sha256: str


def _require_mapping(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(k, str) for k in value):
        raise JourneySpecError(f"{where}: expected a mapping with string keys")
    return value


def _check_keys(data: dict[str, Any], allowed: frozenset[str], where: str) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise JourneySpecError(f"{where}: unknown key(s): {', '.join(unknown)}")


def _require_str(data: dict[str, Any], key: str, where: str, *, allow_empty: bool = False) -> str:
    value = data.get(key)
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise JourneySpecError(f"{where}.{key}: expected a non-empty string")
    return value


def _require_int(
    data: dict[str, Any], key: str, where: str, *, minimum: int, maximum: int | None = None
) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise JourneySpecError(f"{where}.{key}: expected an integer")
    if value < minimum or (maximum is not None and value > maximum):
        bound = f"{minimum}..{maximum}" if maximum is not None else f">= {minimum}"
        raise JourneySpecError(f"{where}.{key}: expected {bound}, got {value}")
    return value


def _str_dict(value: Any, where: str) -> dict[str, str]:
    mapping = _require_mapping(value, where)
    out: dict[str, str] = {}
    for k, v in mapping.items():
        if not isinstance(v, str):
            raise JourneySpecError(f"{where}.{k}: expected a string value")
        out[k] = v
    return out


def _mapping_tuple(value: Any, where: str) -> tuple[dict[str, Any], ...]:
    if not isinstance(value, list):
        raise JourneySpecError(f"{where}: expected a list of mappings")
    return tuple(_require_mapping(item, f"{where}[{i}]") for i, item in enumerate(value))


def _str_tuple(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
        raise JourneySpecError(f"{where}: expected a list of non-empty strings")
    return tuple(value)


def canonical_web_origin(url: str) -> str:
    """Strict WHATWG-aligned origin check for browser journeys (no userinfo/backslashes)."""
    if not isinstance(url, str) or not 1 <= len(url) <= 2048 or "\\" in url or any(
        ord(c) < 0x21 or ord(c) > 0x7E for c in url
    ):
        raise JourneySpecError("invalid or non-ASCII browser URL")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or "@" in parsed.netloc or parsed.username or parsed.password:
        raise JourneySpecError("browser URL must be http(s) without userinfo")
    host = (parsed.hostname or "").lower()
    if not host or host.endswith(".") or "%" in host:
        raise JourneySpecError("invalid browser hostname")
    try:
        port = parsed.port
    except ValueError as exc:
        raise JourneySpecError("invalid browser port") from exc
    if port is not None and not 1 <= port <= 65535:
        raise JourneySpecError("browser port must be in 1..65535")
    if ":" in host:
        host = f"[{host}]"
    default = 80 if parsed.scheme == "http" else 443
    return f"{parsed.scheme}://{host}" if port in (None, default) else f"{parsed.scheme}://{host}:{port}"


def _load_transport_probe(raw: Any, base_url: str, spec_dir: Path) -> tuple[str, dict[str, Any]]:
    if not isinstance(raw, str) or not raw.strip():
        raise JourneySpecError("target.transport_probe: expected a path to an A9 probe JSON file")
    path = Path(raw)
    if not path.is_absolute():
        path = spec_dir / path
    try:
        data = _require_mapping(json.loads(path.read_text(encoding="utf-8")), "transport_probe")
        _check_keys(
            data,
            frozenset(
                {
                    "version",
                    "origin",
                    "verdict",
                    "probed_at",
                    "ttl_days",
                    "probe_evidence_sha256",
                    "allowed_origins",
                }
            ),
            "transport_probe",
        )
        if type(data.get("version")) is not int or data.get("version") != 1 or data.get("verdict") not in ("headed-ok", "headless-ok"):
            raise JourneySpecError(
                "transport_probe: verdict must be headed-ok or headless-ok for automated CDP "
                "(assisted-only and api-exists refuse automated browser launch)"
            )
        probed_at, ttl_days = data.get("probed_at"), data.get("ttl_days")
        if (
            isinstance(probed_at, bool)
            or not isinstance(probed_at, (int, float))
            or not math.isfinite(probed_at)
            or not 0 <= probed_at <= time.time() + 60
            or isinstance(ttl_days, bool)
            or not isinstance(ttl_days, (int, float))
            or not 0 < ttl_days <= 90
        ):
            raise JourneySpecError("transport_probe: invalid probed_at or ttl_days")
        if not isinstance(data.get("probe_evidence_sha256"), str) or not re.fullmatch(
            r"[0-9a-f]{64}", data["probe_evidence_sha256"]
        ):
            raise JourneySpecError("transport_probe: invalid probe_evidence_sha256")
        extras = data.get("allowed_origins", [])
        if not isinstance(extras, list) or not all(isinstance(o, str) for o in extras):
            raise JourneySpecError("transport_probe.allowed_origins: expected a list of origins")
        data["allowed_origins"] = [canonical_web_origin(o) for o in extras]
        data["origin"] = canonical_web_origin(str(data.get("origin")))
        if data["origin"] != canonical_web_origin(base_url):
            raise JourneySpecError("transport_probe.origin does not match base_url origin")
        if time.time() > probed_at + ttl_days * 86_400:
            raise JourneySpecError("transport_probe: probe has expired")
    except OSError as exc:
        raise JourneySpecError(f"cannot read target.transport_probe {path}: {exc}") from exc
    except ValueError as exc:
        raise JourneySpecError(f"invalid target.transport_probe JSON: {exc}") from exc
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest(), data


def _parse_target(raw: dict[str, Any], spec_dir: Path) -> JourneyTarget:
    allowed = frozenset(
        {
            "surface",
            "base_url",
            "viewport",
            "observer_attestation",
            "topology",
            "app_executable",
            "window_title_re",
            "uia_provider",
            "webview_window_class",
            "isolation",
            "fixtures",
            "transport_probe",
        }
    )
    _check_keys(raw, allowed, "target")
    surface = _require_str(raw, "surface", "target")
    if surface not in SURFACES:
        raise JourneySpecError(f"target.surface: expected one of {SURFACES}, got {surface!r}")

    uia_provider = raw.get("uia_provider", "native")
    if uia_provider not in ("native", "webview2"):
        raise JourneySpecError("target.uia_provider: expected 'native' or 'webview2'")
    if ("uia_provider" in raw or "webview_window_class" in raw) and surface != "windows_uia":
        raise JourneySpecError(
            "target.uia_provider / webview_window_class require surface: windows_uia"
        )
    if "webview_window_class" in raw or uia_provider == "webview2":
        if uia_provider != "webview2":
            raise JourneySpecError("target.webview_window_class requires uia_provider: webview2")
        if "webview_window_class" in raw:
            _require_str(raw, "webview_window_class", "target")

    base_url = raw.get("base_url")
    if surface == "web_cdp":
        if not isinstance(base_url, str) or not base_url.strip():
            raise JourneySpecError("target.base_url is required for web_cdp (no default host)")
        parsed = urlparse(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise JourneySpecError(f"target.base_url: expected an http(s) URL, got {base_url!r}")
        canonical_web_origin(base_url)
    elif base_url is not None and not isinstance(base_url, str):
        raise JourneySpecError("target.base_url: expected a string")

    viewport: tuple[int, int] | None = None
    if "viewport" in raw:
        vp = raw["viewport"]
        if (
            not isinstance(vp, list)
            or len(vp) != 2
            or any(isinstance(x, bool) or not isinstance(x, int) or x <= 0 for x in vp)
        ):
            raise JourneySpecError("target.viewport: expected [width, height] positive integers")
        viewport = (vp[0], vp[1])

    observer = raw.get("observer_attestation", "optional")
    if observer not in ("required", "optional", "off"):
        raise JourneySpecError(
            "target.observer_attestation: expected 'required', 'optional', or 'off'"
        )
    options = {
        k: v
        for k, v in raw.items()
        if k not in ("surface", "base_url", "viewport", "observer_attestation")
    }
    probe_sha: str | None = None
    probe_data: dict[str, Any] | None = None
    if surface == "web_cdp" and "transport_probe" in raw and base_url is not None:
        probe_sha, probe_data = _load_transport_probe(raw["transport_probe"], base_url, spec_dir)
    return JourneyTarget(
        surface=surface,
        base_url=base_url if isinstance(base_url, str) else None,
        viewport=viewport,
        observer_attestation=observer,
        options=options,
        transport_probe_sha256=probe_sha,
        transport_probe=probe_data,
    )


def _parse_settle(raw: Any, where: str) -> SettleSpec:
    data = _require_mapping(raw, where)
    _check_keys(data, frozenset({"predicate", "quiet_ms", "timeout_s"}), where)
    return SettleSpec(
        predicate=_require_str(data, "predicate", where),
        quiet_ms=_require_int(data, "quiet_ms", where, minimum=0, maximum=60000),
        timeout_s=_require_int(data, "timeout_s", where, minimum=1, maximum=600),
    )


def _parse_vlm(raw: Any, where: str) -> VlmCheckpoint:
    data = _require_mapping(raw, where)
    _check_keys(data, frozenset({"prompt", "consensus"}), where)
    consensus = data.get("consensus", False)
    if not isinstance(consensus, bool):
        raise JourneySpecError(f"{where}.consensus: expected a boolean")
    return VlmCheckpoint(prompt=_require_str(data, "prompt", where), consensus=consensus)


def _parse_idempotency(raw: Any, where: str) -> IdempotencySpec:
    data = _require_mapping(raw, where)
    _check_keys(data, frozenset({"mode", "unique_key"}), where)
    mode = _require_str(data, "mode", where)
    if mode not in _IDEMPOTENCY_MODES:
        raise JourneySpecError(f"{where}.mode: expected one of {sorted(_IDEMPOTENCY_MODES)}")
    key = data.get("unique_key")
    if key is not None and not isinstance(key, str):
        raise JourneySpecError(f"{where}.unique_key: expected a string")
    return IdempotencySpec(mode=mode, unique_key=key)


def _parse_postconditions(raw: Any, where: str, surface: str) -> tuple[dict[str, Any], ...]:
    """Reject unknown or malformed postconditions before any step can mutate."""
    conds = _mapping_tuple(raw, where)
    if len(conds) > 16:
        raise JourneySpecError(f"{where}: at most 16 postconditions are allowed")
    for i, cond in enumerate(conds):
        keys = set(cond)
        if keys == {"no_browser_launched"} and cond["no_browser_launched"] is True:
            if surface != "windows_fixture":
                raise JourneySpecError(
                    f"{where}[{i}].no_browser_launched: only valid on windows_fixture"
                )
            continue
        if keys == {"env_equals"}:
            mapping = _require_mapping(cond["env_equals"], f"{where}[{i}].env_equals")
            if mapping and all(
                isinstance(k, str) and k and isinstance(v, str) for k, v in mapping.items()
            ):
                continue
        if keys == {"control_value_equals"}:
            check = _require_mapping(
                cond["control_value_equals"], f"{where}[{i}].control_value_equals"
            )
            if set(check) == {"automation_id", "text"}:
                _require_str(check, "automation_id", f"{where}[{i}].control_value_equals")
                if isinstance(check["text"], str):
                    continue
        if keys == {"control_present"}:
            check = _require_mapping(cond["control_present"], f"{where}[{i}].control_present")
            if set(check) <= {"automation_id", "enabled"}:
                _require_str(check, "automation_id", f"{where}[{i}].control_present")
                if "enabled" not in check or type(check["enabled"]) is bool:
                    continue
        raise JourneySpecError(f"{where}[{i}]: unknown or malformed postcondition {sorted(keys)}")
    return conds


def _parse_step(raw: Any, index: int, surface: str) -> JourneyStep:
    where = f"steps[{index}]"
    data = _require_mapping(raw, where)
    allowed = frozenset(
        {
            "id",
            "action",
            "risk",
            "preconditions",
            "expect_state",
            "expect_fields",
            "expect_files",
            "expect_log_row",
            "expect",
            "expect_ui",
            "postconditions",
            "settle",
            "vlm_checkpoint",
            "idempotency",
        }
    )
    _check_keys(data, allowed, where)
    step_id = _require_str(data, "id", where)
    action = _require_mapping(data.get("action"), f"{where}.action")
    kind = _require_str(action, "kind", f"{where}.action")
    if kind not in _ACTION_KINDS[surface]:
        raise JourneySpecError(f"{where}.action.kind: {kind!r} is not valid on surface {surface!r}")
    if kind == "assert_env":
        _require_str(action, "name", f"{where}.action")
        if not isinstance(action.get("equals"), str):
            raise JourneySpecError(f"{where}.action.equals: expected a string")
    if surface == "web_cdp":
        _check_keys(
            action,
            {
                "navigate": frozenset({"kind", "url"}),
                "wait_for": frozenset({"kind", "role", "name", "timeout_ms"}),
                "click": frozenset({"kind", "role", "name"}),
                "download": frozenset({"kind", "role", "name", "save_dir"}),
                "upload": frozenset({"kind", "role", "name"}),
                "fill_form": frozenset({"kind", "fields"}),
                "press_key": frozenset({"kind", "role", "name", "key"}),
            }[kind],
            f"{where}.action",
        )
        if kind == "fill_form":
            fields = action.get("fields")
            if not isinstance(fields, list) or not fields:
                raise JourneySpecError(
                    f"{where}.action.fields: expected a list of semantic {{role, name, value}} objects "
                    "(CSS selectors are not allowed on mutating web_cdp steps)"
                )
            for fi, field in enumerate(fields):
                fmap = _require_mapping(field, f"{where}.action.fields[{fi}]")
                _check_keys(
                    fmap, frozenset({"role", "name", "value"}), f"{where}.action.fields[{fi}]"
                )
                if _require_str(fmap, "role", f"{where}.action.fields[{fi}]") not in (
                    "textbox", "combobox", "checkbox", "radio",
                ):
                    raise JourneySpecError(f"{where}.action.fields[{fi}].role: unsupported fill role")
                _require_str(fmap, "name", f"{where}.action.fields[{fi}]")
                if not isinstance(fmap.get("value"), str):
                    raise JourneySpecError(f"{where}.action.fields[{fi}].value: expected a string")
        elif kind in ("click", "download", "press_key"):
            _require_str(action, "name", f"{where}.action")
            if action.get("role", "button") not in (
                "button", "link", "tab", "menuitem", "checkbox", "radio", "textbox", "combobox",
            ):
                raise JourneySpecError(f"{where}.action.role: unsupported semantic role")
    risk = _require_str(data, "risk", where)
    if risk not in RISK_TIERS:
        raise JourneySpecError(f"{where}.risk: expected one of {RISK_TIERS}, got {risk!r}")

    if kind in _MUTATING_KINDS and risk == "T0":
        raise JourneySpecError(f"{where}: mutating action {kind!r} cannot be tiered risk T0")

    log_row = data.get("expect_log_row")
    expect_state = data.get("expect_state", {})
    merged_expect: dict[str, Any] = {}
    if "expect" in data:
        merged_expect.update(_require_mapping(data["expect"], f"{where}.expect"))
    if "expect_ui" in data and data["expect_ui"] is not None:
        merged_expect.update(_require_mapping(data["expect_ui"], f"{where}.expect_ui"))
    if "expect_state" in data:
        _require_mapping(expect_state, f"{where}.expect_state")
    if any(v is None for v in (*merged_expect.values(), *expect_state.values())):
        raise JourneySpecError(f"{where}: expectation values must not be null")
    postconditions = _parse_postconditions(
        data.get("postconditions", []), f"{where}.postconditions", surface
    )
    ui_postconditions = [c for c in postconditions if "env_equals" not in c]
    if kind in _MUTATING_KINDS and risk in ("T1", "T2"):
        if not (
            ui_postconditions
            or merged_expect
            or expect_state
            or data.get("expect_fields")
            or data.get("expect_files")
            or log_row
        ):
            raise JourneySpecError(
                f"{where}: mutating {risk} step {step_id!r} must declare at least one mechanical postcondition"
            )

    return JourneyStep(
        id=step_id,
        action=dict(action),
        risk=risk,
        preconditions=_mapping_tuple(data.get("preconditions", []), f"{where}.preconditions"),
        expect_state=dict(expect_state) if isinstance(expect_state, dict) else {},
        expect_fields=_str_dict(data["expect_fields"], f"{where}.expect_fields")
        if "expect_fields" in data
        else {},
        expect_files=_str_tuple(data["expect_files"], f"{where}.expect_files")
        if "expect_files" in data
        else (),
        expect_log_row=_require_mapping(log_row, f"{where}.expect_log_row")
        if log_row is not None
        else None,
        expect=merged_expect,
        postconditions=postconditions,
        settle=_parse_settle(data["settle"], f"{where}.settle") if "settle" in data else None,
        vlm_checkpoint=_parse_vlm(data["vlm_checkpoint"], f"{where}.vlm_checkpoint")
        if "vlm_checkpoint" in data
        else None,
        idempotency=_parse_idempotency(data["idempotency"], f"{where}.idempotency")
        if "idempotency" in data
        else None,
    )


def _parse_budgets(raw: Any, step_count: int, vlm_count: int) -> Budgets:
    data = _require_mapping(raw, "budgets") if raw is not None else {}
    _check_keys(
        data,
        frozenset({"max_steps", "step_timeout_s", "vlms_max", "system2_circuit"}),
        "budgets",
    )
    max_steps = (
        _require_int(data, "max_steps", "budgets", minimum=1, maximum=500)
        if "max_steps" in data
        else max(25, step_count)
    )
    if step_count > max_steps:
        raise JourneySpecError(
            f"budgets.max_steps is {max_steps}, but the spec declares {step_count} steps"
        )
    step_timeout_s = (
        _require_int(data, "step_timeout_s", "budgets", minimum=1, maximum=3600)
        if "step_timeout_s" in data
        else 15
    )
    vlms_max = (
        _require_int(data, "vlms_max", "budgets", minimum=0, maximum=100)
        if "vlms_max" in data
        else vlm_count
    )
    if vlm_count > vlms_max:
        raise JourneySpecError(
            f"budgets.vlms_max is {vlms_max}, but the spec declares {vlm_count} VLM checkpoints"
        )
    circuit = data.get("system2_circuit")
    if circuit is None:
        failures, open_ticks = 3, 10
    else:
        c = _require_mapping(circuit, "budgets.system2_circuit")
        _check_keys(
            c, frozenset({"max_consecutive_failures", "open_ticks"}), "budgets.system2_circuit"
        )
        failures = _require_int(c, "max_consecutive_failures", "budgets.system2_circuit", minimum=1)
        open_ticks = _require_int(c, "open_ticks", "budgets.system2_circuit", minimum=1)
    return Budgets(
        max_steps=max_steps,
        step_timeout_s=step_timeout_s,
        vlms_max=vlms_max,
        system2_max_consecutive_failures=failures,
        system2_open_ticks=open_ticks,
    )


def _parse_mismatch(raw: Any) -> MismatchPolicy:
    data = _require_mapping(raw, "on_mismatch") if raw is not None else {}
    _check_keys(data, frozenset({"resnapshot", "max_retries", "fail_closed"}), "on_mismatch")
    resnapshot = data.get("resnapshot", True)
    fail_closed = data.get("fail_closed", True)
    if not isinstance(resnapshot, bool) or not isinstance(fail_closed, bool):
        raise JourneySpecError("on_mismatch: resnapshot and fail_closed must be booleans")
    return MismatchPolicy(
        resnapshot=resnapshot,
        max_retries=_require_int(data, "max_retries", "on_mismatch", minimum=0, maximum=3)
        if "max_retries" in data
        else 1,
        fail_closed=fail_closed,
    )


def load_journey_spec(path: Path) -> JourneySpec:
    """Load and strictly validate a ``version: 2`` journey YAML file."""
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise JourneySpecError(f"cannot read journey spec {path}: {exc}") from exc
    try:
        doc = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise JourneySpecError(f"invalid YAML in {path}: {exc}") from exc

    root = _require_mapping(doc, "root")
    _check_keys(
        root,
        frozenset(
            {
                "version",
                "id",
                "title",
                "role_owner",
                "require_approval_tier",
                "target",
                "state_script",
                "budgets",
                "on_mismatch",
                "steps",
            }
        ),
        "root",
    )
    version = root.get("version")
    if version != SUPPORTED_VERSION:
        raise JourneySpecError(
            f"{path.name}: unsupported version {version!r}; expected {SUPPORTED_VERSION}"
        )
    target = _parse_target(_require_mapping(root.get("target"), "target"), path.parent)
    raw_steps = root.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise JourneySpecError("steps: expected a non-empty list")
    steps = tuple(_parse_step(s, i, target.surface) for i, s in enumerate(raw_steps))
    if target.surface == "web_cdp" and target.transport_probe is None:
        host = (urlparse(target.base_url or "").hostname or "").lower()
        if host not in _LOOPBACK_HOSTS and any(s.action["kind"] in _MUTATING_KINDS for s in steps):
            raise JourneySpecError(
                "target.transport_probe is required for mutating web_cdp journeys on non-loopback origins"
            )
    ids = [s.id for s in steps]
    if len(set(ids)) != len(ids):
        raise JourneySpecError("steps: step ids must be unique")

    tier = root.get("require_approval_tier")
    if tier is not None and tier not in ("two-human", "single-reviewer"):
        raise JourneySpecError("require_approval_tier: expected 'two-human' or 'single-reviewer'")
    state_script = root.get("state_script")
    if state_script is not None and not isinstance(state_script, str):
        raise JourneySpecError("state_script: expected a string")
    vlm_count = sum(1 for s in steps if s.vlm_checkpoint is not None)
    fixtures = target.options.get("fixtures") or {}
    if not isinstance(fixtures, dict):
        raise JourneySpecError("target.fixtures: expected a mapping")

    return JourneySpec(
        path=path,
        journey_id=_require_str(root, "id", "root"),
        title=_require_str(root, "title", "root"),
        role_owner=_require_str(root, "role_owner", "root"),
        require_approval_tier=tier,
        target=target,
        state_script=state_script,
        steps=steps,
        budgets=_parse_budgets(root.get("budgets"), len(steps), vlm_count),
        on_mismatch=_parse_mismatch(root.get("on_mismatch")),
        fixtures=dict(fixtures),
        raw_text=raw_text,
        sha256=hashlib.sha256(raw_text.encode("utf-8")).hexdigest(),
    )
