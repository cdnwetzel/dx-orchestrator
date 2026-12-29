"""dx runner — inspect and stop dx-managed per-role inference processes.

``dx run`` starts these on demand when a role's manifest entry carries a
``runner:`` block; this verb is the operator's handle on what is running and
the clean way to tear one down. Read-only except for ``stop``.
"""

from __future__ import annotations

import argparse

from ._argtypes import SubParsers
from .runner_manager import runner_status, stop_runner


def register_runner_subcommand(subparsers: SubParsers) -> None:
    parser = subparsers.add_parser(
        "runner",
        help="Inspect or stop a dx-managed per-role llama-server "
        "(started by `dx run` when the manifest role has a runner: block)",
    )
    parser.add_argument(
        "action",
        choices=["status", "stop"],
        help="status: report pid/port/health/log; stop: SIGTERM the dx-owned "
        "process and remove its state file",
    )
    parser.add_argument("role", help="Role slug as named in the manifest")
    parser.set_defaults(func=_cmd_runner)


def _cmd_runner(args: argparse.Namespace) -> int:
    if args.action == "status":
        print(runner_status(args.role))
        return 0
    stopped = stop_runner(args.role)
    if stopped:
        print(f"{args.role}: runner stopped")
    else:
        print(f"{args.role}: no dx-owned runner was running")
    return 0
