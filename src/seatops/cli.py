"""Command line entry point: `seatops <command>`."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time

from .config import load_dotenv


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    uvicorn.run("seatops.web.api:create_app", factory=True, host=args.host, port=args.port,
                log_level="info")
    return 0


def _mcp(args: argparse.Namespace) -> int:
    from .app import build_context
    from .mcp_server import PRINCIPALS, Session, build_server

    ctx = build_context()
    server = build_server(ctx, PRINCIPALS[args.principal], Session(requester_id=args.requester))
    if args.transport == "stdio":
        server.run("stdio")  # stdout carries the protocol; logs go to stderr
    else:
        server.run("streamable-http", host=args.host, port=args.port)
    return 0


def _seed(_: argparse.Namespace) -> int:
    from .app import build_context

    ctx = build_context()
    ctx.reset()
    print(f"Demo world restored in {ctx.settings.data_dir}")
    return 0


def _audit(args: argparse.Namespace) -> int:
    from .app import build_context

    store = build_context().store
    if args.audit_command == "verify":
        result = store.verify_audit()
        if result["ok"]:
            print(f"OK: {result['entries']} entries, head {result['head'][:16]}")
            return 0
        print(f"BROKEN at entry #{result['broken_at']} (after {result['entries']} valid entries)")
        return 1
    for entry in reversed(store.audit_entries(limit=args.limit, newest_first=True)):
        stamp = time.strftime("%H:%M:%S", time.localtime(entry["ts"]))
        subject = " ".join(filter(None, (entry["run_id"], entry["change_set_id"])))
        print(f"#{entry['id']:<5} {stamp} {entry['actor']:<22} {entry['action']:<30} {subject:<18} "
              f"{json.dumps(entry['payload'], ensure_ascii=False)[:110]}")
    return 0


def _eval(args: argparse.Namespace) -> int:
    from .evals.runner import run_cli

    return asyncio.run(run_cli(args))


def _replay(args: argparse.Namespace) -> int:
    from .evals.replay import replay_cli

    return asyncio.run(replay_cli(args))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="seatops",
        description="Seat-move workflow: MCP tool server, approval-gated agent, evals.")
    commands = parser.add_subparsers(dest="command", required=True)

    serve = commands.add_parser("serve", help="run the web app (API and approval console)")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.set_defaults(func=_serve)

    mcp = commands.add_parser("mcp", help="run the MCP tool server for any MCP client")
    mcp.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    mcp.add_argument("--principal", choices=("agent", "ops"), default="agent",
                     help="which scopes the connected client gets (default: agent)")
    mcp.add_argument("--as", dest="requester", metavar="EMPLOYEE_ID",
                     help="employee that proposals from this session are attributed to")
    mcp.add_argument("--host", default="127.0.0.1")
    mcp.add_argument("--port", type=int, default=8765)
    mcp.set_defaults(func=_mcp)

    seed = commands.add_parser("seed", help="restore the demo world and clear all history")
    seed.set_defaults(func=_seed)

    audit = commands.add_parser("audit", help="inspect the audit log")
    audit_commands = audit.add_subparsers(dest="audit_command", required=True)
    audit_commands.add_parser("verify", help="recompute the hash chain")
    tail = audit_commands.add_parser("tail", help="print the newest entries")
    tail.add_argument("--limit", type=int, default=40)
    audit.set_defaults(func=_audit)

    evals = commands.add_parser("eval", help="run the eval suite against a model")
    evals.add_argument("--model", default="offline",
                       help="offline | deepseek[:model-id][+thinking] | openai[:model-id] | "
                            "reference (play back each case's reference solution). "
                            "Default: offline")
    evals.add_argument("--suite", action="append",
                       help="only this suite; repeatable (safety, task, clarify, policy, injection)")
    evals.add_argument("--tier", choices=("core", "hard"),
                       help="only this tier: core is the bar, hard leaves headroom above it")
    evals.add_argument("--case", action="append",
                       help="only cases whose id contains this text (repeatable)")
    evals.add_argument("--repeat", type=int, default=1,
                       help="trials per case; a case passes only if every trial passes")
    evals.add_argument("--concurrency", type=int, default=4)
    evals.add_argument("--cases-dir", default="evals/cases")
    evals.add_argument("--out", default="evals/reports", help="where reports are written")
    evals.add_argument("--min-pass-rate", type=float, default=0.0,
                       help="fail the command if the non-safety pass rate is below this (0-1)")
    evals.add_argument("--baseline", action="store_true",
                       help="also save the report as baseline-<model> (the copy kept in git)")
    evals.add_argument("--compare", metavar="REPORT.json",
                       help="fail if a case that passed in this earlier report now fails")
    evals.add_argument("--verbose", action="store_true", help="print every failed check")
    evals.set_defaults(func=_eval)

    replay = commands.add_parser(
        "replay", help="re-run a recorded run's model decisions in a sandbox and compare")
    replay.add_argument("run_id")
    replay.add_argument("--world", choices=("fresh", "current"), default="fresh",
                        help="sandbox starts from the seed world or a copy of current data")
    replay.set_defaults(func=_replay)
    return parser


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr,
                        format="%(levelname)s %(name)s: %(message)s")
    args = build_parser().parse_args(argv)
    return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
