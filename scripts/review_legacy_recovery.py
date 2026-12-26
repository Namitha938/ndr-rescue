"""Offline, authenticated operator review for untrusted v6 STOP recovery history.

This utility performs no network or TMS calls. Use an explicit primary database
path and the configured STOP_RECOVERY_OPERATOR_ID/TOKEN environment variables.
"""

import argparse
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.database import Database
from app.suppression import StopSuppressionStore, is_lockout_generation


def parser() -> argparse.ArgumentParser:
    def generation_value(value: str) -> str:
        if not is_lockout_generation(value):
            raise argparse.ArgumentTypeError("generation must be 32 lowercase UUID hex characters")
        return value

    result = argparse.ArgumentParser(description=__doc__)
    subcommands = result.add_subparsers(dest="command", required=True)
    for name in ("review-case", "finalize-episode"):
        command = subcommands.add_parser(name)
        command.add_argument("--db", required=True, help="explicit primary SQLite path")
        command.add_argument("--episode", required=True)
        command.add_argument("--decision", required=True, choices=("historically_cleared", "unresolved"))
        command.add_argument("--evidence", required=True, help="durable ticket or incident reference")
        command.add_argument("--reason", required=True, help="operator's review rationale")
        if name == "review-case":
            command.add_argument("--case", required=True)
    ambiguity = subcommands.add_parser("resolve-ambiguity")
    ambiguity.add_argument("--stop-db", required=True, help="explicit STOP sidecar SQLite path")
    ambiguity.add_argument("--awb", required=True)
    ambiguity.add_argument("--evidence", required=True, help="durable ticket or incident reference")
    ambiguity.add_argument("--reason", required=True, help="operator's review rationale")
    lockout = subcommands.add_parser("resolve-sidecar-lockout")
    lockout.add_argument("--stop-db", required=True, help="explicit STOP sidecar SQLite path")
    lockout.add_argument("--generation", required=True, type=generation_value,
                         help="exact active lockout generation reviewed")
    lockout.add_argument("--evidence", required=True, help="durable ticket or incident reference")
    lockout.add_argument("--reason", required=True, help="operator's review rationale")
    generation = subcommands.add_parser("sidecar-lockout-generation")
    generation.add_argument("--stop-db", required=True, help="explicit STOP sidecar SQLite path")
    repair = subcommands.add_parser("repair-sidecar-lockout-marker")
    repair.add_argument("--stop-db", required=True, help="explicit STOP sidecar SQLite path")
    repair.add_argument("--generation", required=True, type=generation_value,
                        help="exact active database generation to bind to the marker")
    repair.add_argument("--evidence", required=True, help="durable ticket or incident reference")
    repair.add_argument("--reason", required=True, help="operator's review rationale")
    return result


def main() -> int:
    arguments = parser().parse_args()
    operator_id = os.getenv("STOP_RECOVERY_OPERATOR_ID", "")
    operator_token = os.getenv("STOP_RECOVERY_OPERATOR_TOKEN", "")
    if not operator_id or len(operator_token) < 32:
        print("STOP recovery operator credentials are not configured", file=sys.stderr)
        return 2

    if arguments.command in {
        "resolve-ambiguity", "resolve-sidecar-lockout", "sidecar-lockout-generation",
        "repair-sidecar-lockout-marker",
    }:
        store = StopSuppressionStore(arguments.stop_db)
        try:
            if arguments.command == "resolve-ambiguity":
                store.initialize()
                store.resolve_awb_ambiguity(
                    arguments.awb, operator_id, operator_token, arguments.evidence, arguments.reason
                )
                print("AWB ambiguity resolution recorded")
            elif arguments.command == "resolve-sidecar-lockout":
                store.resolve_global_lockout(
                    operator_id, operator_token, arguments.evidence, arguments.reason,
                    arguments.generation,
                )
                print("sidecar global lockout resolution recorded; restart and verify readiness")
            elif arguments.command == "repair-sidecar-lockout-marker":
                store.repair_global_lockout_marker(
                    operator_id, operator_token, arguments.evidence, arguments.reason,
                    arguments.generation,
                )
                print("sidecar lockout marker repaired for the reviewed database generation")
            else:
                print(store.current_global_lockout_generation())
            return 0
        except Exception as error:
            print(f"AWB ambiguity resolution failed: {type(error).__name__}", file=sys.stderr)
            return 1
        finally:
            store.close()

    database = Database(arguments.db)
    try:
        database.initialize()
        if arguments.command == "review-case":
            database.review_legacy_recovery_case(
                arguments.episode, arguments.case, operator_id, operator_token,
                arguments.evidence, arguments.reason, arguments.decision,
            )
            print("legacy case review recorded")
        else:
            replacement = database.finalize_legacy_recovery_episode(
                arguments.episode, operator_id, operator_token,
                arguments.evidence, arguments.reason, arguments.decision,
            )
            print("legacy episode review recorded")
            if replacement:
                print(f"new unresolved recovery episode created: {replacement}")
        return 0
    except Exception as error:
        print(f"legacy recovery review failed: {type(error).__name__}", file=sys.stderr)
        return 1
    finally:
        database.close()


if __name__ == "__main__":
    raise SystemExit(main())
