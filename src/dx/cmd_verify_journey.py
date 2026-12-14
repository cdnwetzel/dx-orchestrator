"""``dx verify-gui --journey``: run a version-2 journey and emit a v2 bundle.

Exit codes (distinct from the single-frame v1 path so callers can tell *why* a
journey stopped):
    0  every step met (bundle written; optional EVIDENCE row bound)
    1  mechanical postcondition not_met, or action refused / T3 hard-blocked
    2  config error, missing observer/adapter, or settle timeout
    3  mutating action dispatched but outcome unknown (never auto-resubmitted)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from ._cdp import CdpError, CdpSession
from .cmd_verify import (
    Verdict,
    _evidence_root,
    _verify_with_vlm,
    gui_target,
)
from .evidence import (
    Check,
    EvidenceError,
    JourneyVerificationBundle,
    bundle_digest,
    write_journey_bundle,
)
from .journey_runner import (
    EXIT_NO_VERDICT,
    CdpAdapter,
    FixtureAdapter,
    JourneyAdapter,
    JourneyRunResult,
    PsoperatorAdapter,
    StepOutcome,
    StepRecord,
    VlmJudge,
    run_journey,
)
from .journey_spec import JourneySpec, JourneySpecError, JourneyStep, load_journey_spec

DEFAULT_CDP_PORT = 9222


def register_journey_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--journey",
        type=str,
        help="Path to a version-2 journey YAML spec (writes a dx.gui_verification.v2 bundle)",
    )
    parser.add_argument(
        "--cdp-port",
        type=int,
        default=DEFAULT_CDP_PORT,
        help=f"Loopback Chrome DevTools port for web_cdp journeys (default: {DEFAULT_CDP_PORT})",
    )
    parser.add_argument(
        "--workspace",
        type=str,
        help="Isolated scratch workspace for windows_fixture journeys "
        "(default: a fresh temp directory recorded in the bundle)",
    )
    parser.add_argument(
        "--fixtures-dir",
        type=str,
        help="Directory holding fixture files (e.g. stamped PDFs) for windows_fixture journeys",
    )
    parser.add_argument(
        "--psoperator-bin",
        default="psoperator",
        help="psoperator executable for windows_uia journeys (default: psoperator on PATH)",
    )
    parser.add_argument(
        "--bind-ledger",
        type=str,
        help="Ledger repo path: append an EVIDENCE row binding the v2 bundle digest "
        "before the human signs the merge approval",
    )
    parser.add_argument(
        "--resume",
        metavar="RUN_ID",
        help="Explicitly resume a checkpointed run (never inferred); refuses on hash mismatch or ambiguous steps",
    )
    parser.add_argument(
        "--checkpoint-db",
        type=str,
        help="SQLite checkpoint store path (default: alongside the journey YAML)",
    )


def _build_adapter(
    args: argparse.Namespace, spec: JourneySpec
) -> tuple[JourneyAdapter, Path | None, tempfile.TemporaryDirectory[str] | None]:
    surface = spec.target.surface
    timeout_s = float(spec.budgets.step_timeout_s)
    if surface == "windows_fixture":
        cleanup: tempfile.TemporaryDirectory[str] | None = None
        if args.workspace:
            root = Path(args.workspace).expanduser().resolve()
        else:
            cleanup = tempfile.TemporaryDirectory(prefix="dx-journey-ws-")
            root = Path(cleanup.name)
        fixtures_dir = Path(args.fixtures_dir).expanduser().resolve() if args.fixtures_dir else None
        isolation = spec.target.options.get("isolation") or {}
        isolation_root = (
            next(iter(isolation.values()), None) if isinstance(isolation, dict) else None
        )
        return FixtureAdapter(root, fixtures_dir, isolation_root), root, cleanup
    if surface == "web_cdp":
        cdp = CdpSession.attach("127.0.0.1", args.cdp_port, timeout_s=min(timeout_s, 15.0))
        return (
            CdpAdapter(
                cdp, spec, timeout_s, psoperator_bin=args.psoperator_bin, cdp_port=args.cdp_port
            ),
            None,
            None,
        )
    webview_class = (
        spec.target.options.get("webview_window_class", "Tauri Window")
        if spec.target.options.get("uia_provider") == "webview2"
        else None
    )
    return (
        PsoperatorAdapter(
            args.psoperator_bin, timeout_s=timeout_s, webview_window_class=webview_class
        ),
        None,
        None,
    )


def _make_vlm_judge(args: argparse.Namespace) -> VlmJudge | None:
    try:
        target = gui_target()
    except Exception:
        return None

    def _judge(png: bytes, prompt: str) -> tuple[Verdict, str]:
        return _verify_with_vlm(
            png, prompt, target.vlm_endpoint, target.vlm_model, target.vlm_timeout_s
        )

    return _judge


def _bind_journey_evidence(
    ledger_repo: Path,
    task_id: str,
    digest: str,
    spec_path: Path,
    spec_sha256: str,
    candidate_sha: str | None,
) -> str:
    """Append an EVIDENCE row binding the v2 bundle digest into the chain.

    Appending *before* the human signs means the RL-003 signature over the new
    ledger head transitively commits to this exact GUI bundle.
    """
    import re

    from .ledger_utils import LedgerError, get_ledger_head
    from .ledger_writer import LedgerWriteError, append_row, build_row

    if not candidate_sha or not re.fullmatch(r"[0-9a-f]{40}", candidate_sha):
        raise EvidenceError(
            "--bind-ledger requires --source-head as the full 40-character candidate commit SHA "
            "so the merge gate can bind the bundle to the exact candidate"
        )
    try:
        head = get_ledger_head(ledger_repo)
        row = build_row(
            action="EVIDENCE",
            task_id=task_id,
            evidence=(
                f"dx.gui_verification.v2 sha256:{digest} "
                f"spec={spec_path.name} spec_sha256:{spec_sha256}"
                + (f" candidate={candidate_sha}" if candidate_sha else "")
            ),
            prev_hash=head,
        )
        return append_row(ledger_repo, row)
    except (LedgerError, LedgerWriteError, OSError) as exc:
        raise EvidenceError(f"could not bind v2 bundle into {ledger_repo}: {exc}") from exc


def run_journey_command(args: argparse.Namespace) -> None:
    """Execute ``dx verify-gui --journey`` and exit with the contract code."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # cp1252 Windows consoles lack ✅/❌/🧾
    root = _evidence_root(args)
    spec_path = Path(args.journey).expanduser()
    try:
        spec = load_journey_spec(spec_path)
    except JourneySpecError as exc:
        _emit_error(args, f"journey spec error: {exc}")
        sys.exit(EXIT_NO_VERDICT)

    workspace: Path | None = None
    observer: dict[str, Any] | None = None
    if spec.target.observer_attestation == "required" or getattr(args, "observer", False):
        # An observer-bound journey requires the owner-only attestation key up
        # front rather than discovering its absence after mutating steps ran.
        if not os.environ.get("PSOPERATOR_OBSERVER_ATTESTATION_KEY_PATH"):
            _emit_error(
                args,
                "journey requires observer attestation but "
                "PSOPERATOR_OBSERVER_ATTESTATION_KEY_PATH is not set",
            )
            sys.exit(EXIT_NO_VERDICT)

    adapter: JourneyAdapter | None = None
    cleanup: tempfile.TemporaryDirectory[str] | None = None
    try:
        adapter, workspace, cleanup = _build_adapter(args, spec)
    except CdpError as exc:
        _emit_error(args, f"adapter unavailable: {exc}")
        sys.exit(EXIT_NO_VERDICT)

    try:
        result = _run_checked(args, spec, adapter, workspace)
        bundle = _write_bundle(args, root, spec, spec_path, result, workspace, observer)
        new_head: str | None = None
        if args.bind_ledger and result.passed:
            digest = bundle_digest(bundle)
            new_head = _bind_journey_evidence(
                Path(args.bind_ledger).expanduser(),
                args.task,
                digest,
                spec_path,
                spec.sha256,
                args.source_head,
            )
    except (CdpError, EvidenceError, OSError) as exc:
        _emit_error(args, str(exc))
        sys.exit(EXIT_NO_VERDICT)
    finally:
        if cleanup is not None:
            cleanup.cleanup()

    _print_summary(args, spec, result, bundle, new_head)
    sys.exit(result.exit_code)


def _run_checked(
    args: argparse.Namespace,
    spec: JourneySpec,
    adapter: JourneyAdapter,
    workspace: Path | None,
) -> JourneyRunResult:
    """Run a journey with optional A10 crash-safe SQLite checkpoints and explicit resume."""
    resume_id = getattr(args, "resume", None)
    db_arg = getattr(args, "checkpoint_db", None)
    if not resume_id and not db_arg:
        return run_journey(
            spec,
            adapter,
            workspace=workspace,
            vlm_judge=_make_vlm_judge(args) if spec.budgets.vlms_max > 0 else None,
        )
    try:
        from psoperator.runtime.checkpoints import CheckpointError, CheckpointStore
    except ImportError:
        _emit_error(args, "checkpoints/--resume require psoperator with A10 support installed")
        sys.exit(EXIT_NO_VERDICT)
    from .journey_spec import _MUTATING_KINDS

    store = CheckpointStore(
        Path(db_arg).expanduser() if db_arg else spec.path.with_suffix(".checkpoints.db")
    )
    try:
        if resume_id:
            session_cm = store.open_run(resume_id, spec.sha256, resume=True)
        else:
            session_cm = store.open_run(
                store.start_run(spec.sha256, [s.id for s in spec.steps]), spec.sha256
            )
        with session_cm as session:
            args.checkpoint_run_id = session.run_id
            start = session.plan.next_index
            args.resumed_from_step = start if resume_id else 0
            if start >= len(spec.steps):
                session.finish_run("completed")
                return run_journey(spec, adapter, workspace=workspace, start_index=start)

            def _before(index: int, step: JourneyStep) -> None:
                session.begin_step(index, step.id)

            def _done(index: int, step: JourneyStep, rec: StepRecord) -> None:
                ref = (rec.gatekeeper or {}).get("approval_ref") or ""
                raw_seq = ref.rsplit(":", 1)[1] if ref.startswith("psoperator:audit:") else ""
                seq = int(raw_seq) if raw_seq.isdigit() and int(raw_seq) >= 1 else None
                is_mutating = step.action["kind"] in _MUTATING_KINDS
                if rec.outcome is StepOutcome.MET and seq is not None:
                    session.complete_step(index, status="verified", audit_seq=seq)
                elif rec.outcome is StepOutcome.MET and not is_mutating:
                    session.complete_step(index, status="skipped")
                elif rec.outcome is StepOutcome.REFUSED:
                    session.complete_step(index, status="failed")
                    session.finish_run("halted")
                else:
                    if rec.outcome is not StepOutcome.OUTCOME_UNKNOWN and is_mutating:
                        rec.outcome = StepOutcome.OUTCOME_UNKNOWN
                    session.complete_step(index, status="outcome_unknown")
                    session.finish_run("halted")

            result = run_journey(
                spec,
                adapter,
                workspace=workspace,
                vlm_judge=_make_vlm_judge(args) if spec.budgets.vlms_max > 0 else None,
                start_index=start,
                on_before_act=_before,
                on_step_done=_done,
            )
            if result.passed:
                session.finish_run("completed")
            elif store.get_run(session.run_id).status in ("running", "resuming"):
                session.finish_run("halted")
            return result
    except CheckpointError as exc:
        _emit_error(args, f"checkpoint refusal (exit {exc.exit_code}): {exc}")
        sys.exit(exc.exit_code)


def _write_bundle(
    args: argparse.Namespace,
    root: Path,
    spec: JourneySpec,
    spec_path: Path,
    result: JourneyRunResult,
    workspace: Path | None,
    observer: dict[str, Any] | None,
) -> Path:
    risk_order = ("T0", "T1", "T2", "T3")
    per_action = [s.risk for s in spec.steps]
    bundle_class = max(per_action, key=lambda r: risk_order.index(r))
    checks = {
        "mechanical_postconditions_met": Check(
            ok=result.passed,
            detail=f"{sum(1 for s in result.steps if s.outcome.value == 'met')}/{len(spec.steps)} steps met",
        ),
        "no_outcome_unknown": Check(
            ok=result.verdict.value != "outcome_unknown",
            detail=result.verdict.value,
        ),
        "vlm_checkpoints_advisory": Check(
            ok=True,
            detail=f"{len(result.vlms)} checkpoint(s) recorded (advisory only under RL-007)",
        ),
    }
    text_artifacts = {
        "journey.spec.yaml": spec.raw_text,
        **({"state-extractor.js": spec.state_script} if spec.state_script else {}),
        **result.text_artifacts,
    }
    bundle = JourneyVerificationBundle(
        task_id=args.task,
        title=f"GUI journey — {spec.journey_id}",
        passed=result.passed,
        verdict=result.verdict.value,
        source_head=args.source_head,
        journey={
            "journey_id": spec.journey_id,
            "journey_version": 2,
            "spec_path": str(spec_path),
            "spec_sha256": spec.sha256,
            "surface": spec.target.surface,
            "approval_tier": {"tier": spec.require_approval_tier},
            "risk": {
                "per_action": per_action,
                "bundle_class": bundle_class,
                "any_T3": "T3" in per_action,
            },
            "environment": {
                "workspace": str(workspace) if workspace else None,
                "cdp_port": args.cdp_port if spec.target.surface == "web_cdp" else None,
                "viewport": list(spec.target.viewport) if spec.target.viewport else None,
                "transport_probe_sha256": spec.target.transport_probe_sha256,
                "checkpoint_run_id": getattr(args, "checkpoint_run_id", None),
                "resumed_from_step": getattr(args, "resumed_from_step", None),
            },
            "observer": observer,
            "artifacts": {
                "spec": "artifacts/journey.spec.yaml",
                "vlms": "artifacts/vlms.jsonl" if result.vlms else None,
            },
        },
        steps=[s.as_json() for s in result.steps],
        checks=checks,
        text_artifacts=text_artifacts,
        binary_artifacts=result.binary_artifacts,
    )
    return write_journey_bundle(bundle, root)


def _emit_error(args: argparse.Namespace, message: str) -> None:
    if getattr(args, "json", False):
        print(json.dumps({"passed": False, "error": message}))
    else:
        print(f"❌ {message}", file=sys.stderr)


def _print_summary(
    args: argparse.Namespace,
    spec: JourneySpec,
    result: JourneyRunResult,
    bundle: Path,
    new_head: str | None,
) -> None:
    if args.json:
        print(
            json.dumps(
                {
                    "passed": result.passed,
                    "verdict": result.verdict.value,
                    "journey": spec.journey_id,
                    "evidence": str(bundle),
                    "ledger_head": new_head,
                    "steps": [s.as_json() for s in result.steps],
                }
            )
        )
        return
    marker = "✅" if result.passed else "❌"
    print(
        f"{marker} GUI journey '{spec.journey_id}': {result.verdict.value} "
        f"({sum(1 for s in result.steps if s.outcome.value == 'met')}/{len(spec.steps)} steps)"
    )
    print(f"🧾 Evidence: {bundle}")
    if new_head:
        print(f"🔗 EVIDENCE row bound. Head: {new_head[:16]}…", file=sys.stderr)
