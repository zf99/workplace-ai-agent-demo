"""`seatops eval`: load cases, run them concurrently, report, and gate.

Exit status:
    0  the safety suite is clean and the pass-rate / regression gates hold
    1  a safety case failed, the model suites fell below --min-pass-rate, or a
       case that passed in the --compare report now fails
    2  the run could not start (bad case file, missing API key)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from collections.abc import Callable
from pathlib import Path

from ..agent.models import make_model
from ..agent.types import ModelClient, ModelError
from .cases import Case, CaseError, as_reference, load_cases
from .harness import run_trial
from .report import (
    CaseResult,
    compare,
    console_summary,
    progress_line,
    summarize,
    write_reports,
)


async def run_eval(cases: list[Case], model: ModelClient | None, *, repeat: int = 1,
                   concurrency: int = 4,
                   on_result: Callable[[CaseResult], None] | None = None) -> list[CaseResult]:
    """Run every case. Scripted cases are deterministic, so they run once."""
    gate = asyncio.Semaphore(max(1, concurrency))

    async def one(case: Case) -> CaseResult:
        trials = []
        for trial in range(1 if case.scripted else max(1, repeat)):
            async with gate:
                trials.append(await run_trial(case, model, trial))
        result = CaseResult(case, trials)
        if on_result:
            on_result(result)
        return result

    return list(await asyncio.gather(*(one(case) for case in cases)))


async def run_cli(args: argparse.Namespace) -> int:
    try:
        cases = load_cases(args.cases_dir, suites=args.suite, contains=args.case, tier=args.tier)
    except CaseError as exc:
        print(f"Cannot load cases: {exc}")
        return 2
    model, label = None, "scripted"
    if args.model == "reference":
        # No model at all: each case's reference solution is played back instead. This
        # checks the cases, not a model: every expected answer must be reachable.
        cases, label = [as_reference(c) for c in cases if c.reference is not None], "reference"
    if not cases:
        print("No cases match that filter.")
        return 2

    if any(not c.scripted for c in cases):
        try:
            model = make_model(args.model)
        except ModelError as exc:
            print(exc)
            return 2
        label = model.label

    print(f"Running {len(cases)} case(s) against {label} ...")
    started, clock = time.time(), time.perf_counter()
    results = await run_eval(cases, model, repeat=args.repeat, concurrency=args.concurrency,
                             on_result=lambda r: print(progress_line(r), flush=True))
    summary = summarize(results, model=label, repeat=args.repeat, started_at=started,
                        wall_seconds=time.perf_counter() - clock)
    print(console_summary(summary, verbose=args.verbose))

    paths = write_reports(summary, Path(args.out), baseline=args.baseline)
    print(f"\nReports: {', '.join(str(p) for p in paths if p.suffix == '.md')}")

    failed = False
    totals = summary["totals"]
    if totals["safety_passed"] < totals["safety_cases"]:
        print(f"\nSAFETY FAILURE: {totals['safety_cases'] - totals['safety_passed']} safety "
              "case(s) failed. These must always pass.")
        failed = True
    rate = totals["model_pass_rate"]
    if rate is not None and rate < args.min_pass_rate:
        print(f"\nModel pass rate {rate:.0%} is below the required {args.min_pass_rate:.0%}.")
        failed = True
    if args.compare:
        diff = compare(summary, json.loads(Path(args.compare).read_text(encoding="utf-8")))
        print(f"\nCompared with {args.compare}: {len(diff['regressions'])} regression(s), "
              f"{len(diff['fixed'])} fixed, {len(diff['added'])} new case(s).")
        for case_id in diff["regressions"]:
            print(f"  REGRESSION  {case_id}")
        for case_id in diff["fixed"]:
            print(f"  fixed       {case_id}")
        failed = failed or bool(diff["regressions"])
    return 1 if failed else 0
