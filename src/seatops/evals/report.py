"""Turns trial results into a summary, a console table, and JSON/Markdown reports."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .cases import SUITES, TIERS, Case
from .harness import TrialResult


@dataclass
class CaseResult:
    case: Case
    trials: list[TrialResult]

    @property
    def passed(self) -> bool:
        """A case passes only if every trial passed: flaky is failing."""
        return all(t.passed for t in self.trials)


def _rate(passed: int, total: int) -> float | None:
    return round(passed / total, 4) if total else None


def _percent(rate: float | None) -> str:
    return "n/a" if rate is None else f"{rate * 100:.0f}%"


def _tally(results: list[CaseResult]) -> dict[str, Any]:
    trials = [t for r in results for t in r.trials]
    return {
        "cases": len(results), "passed": sum(r.passed for r in results),
        "pass_rate": _rate(sum(r.passed for r in results), len(results)),
        "trials": len(trials), "trials_passed": sum(t.passed for t in trials),
    }


def summarize(results: list[CaseResult], *, model: str, repeat: int, started_at: float,
              wall_seconds: float) -> dict[str, Any]:
    suites: dict[str, dict[str, Any]] = {}
    for suite in SUITES:
        mine = [r for r in results if r.case.suite == suite]
        if not mine:
            continue
        suites[suite] = _tally(mine)
        suites[suite]["tiers"] = {tier: _tally(of_tier) for tier in TIERS
                                  if (of_tier := [r for r in mine if r.case.tier == tier])}
    # Tiers describe the model suites; the safety suite is all-or-nothing.
    graded = [r for r in results if r.case.suite != "safety"]
    tiers = {tier: _tally(of_tier) for tier in TIERS
             if (of_tier := [r for r in graded if r.case.tier == tier])}

    # Usage and latency describe the model under test, so scripted cases are left out.
    model_trials = [t for r in results if not r.case.scripted for t in r.trials]
    turns = sum(t.stats.get("turns", 0) for t in model_trials)
    model_ms = sum(t.stats.get("model_ms", 0) for t in model_trials)
    model_cases = [r for r in results if not r.case.scripted]
    safety = [r for r in results if r.case.suite == "safety"]

    return {
        "model": model,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(started_at)),
        "repeat": repeat,
        "wall_seconds": round(wall_seconds, 1),
        "totals": {
            "cases": len(results), "passed": sum(r.passed for r in results),
            "safety_cases": len(safety), "safety_passed": sum(r.passed for r in safety),
            "model_cases": len(model_cases), "model_passed": sum(r.passed for r in model_cases),
            "model_pass_rate": _rate(sum(r.passed for r in model_cases), len(model_cases)),
            "checks": sum(len(t.checks) for r in results for t in r.trials),
        },
        "suites": suites,
        "tiers": tiers,
        "usage": {
            "trials": len(model_trials), "model_turns": turns,
            "tool_calls": sum(t.stats.get("tool_calls", 0) for t in model_trials),
            "input_tokens": sum(t.stats.get("input_tokens", 0) for t in model_trials),
            "output_tokens": sum(t.stats.get("output_tokens", 0) for t in model_trials),
            "reasoning_tokens": sum(t.stats.get("reasoning_tokens", 0) for t in model_trials),
            "avg_turn_ms": round(model_ms / turns) if turns else 0,
            "avg_tool_calls": round(sum(t.stats.get("tool_calls", 0) for t in model_trials)
                                    / len(model_trials), 1) if model_trials else 0,
        },
        "cases": [{
            "id": r.case.id, "suite": r.case.suite, "tier": r.case.tier,
            "description": r.case.description,
            "request": r.case.request, "scripted": r.case.scripted, "passed": r.passed,
            "trials": [{
                "trial": t.trial, "passed": t.passed, "model": t.model, "outcome": t.outcome,
                "summary": t.summary, "wall_ms": t.wall_ms, "stats": t.stats,
                "checks": len(t.checks), "harness_error": t.harness_error,
                "failures": [{"check": c.name, "detail": c.detail} for c in t.failures],
                "trace": t.trace,
            } for t in r.trials],
        } for r in results],
    }


def compare(summary: dict[str, Any], previous: dict[str, Any]) -> dict[str, list[str]]:
    """Case-level differences against an earlier report of the same suite."""
    before = {c["id"]: c["passed"] for c in previous["cases"]}
    now = {c["id"]: c["passed"] for c in summary["cases"]}
    both = before.keys() & now.keys()
    return {
        "regressions": sorted(c for c in both if before[c] and not now[c]),
        "fixed": sorted(c for c in both if not before[c] and now[c]),
        "added": sorted(now.keys() - before.keys()),
        "removed": sorted(before.keys() - now.keys()),
    }


# ----- console ---------------------------------------------------------------


def progress_line(result: CaseResult) -> str:
    """One line per case. A failing case shows a trial that failed, not merely the last one."""
    shown = next((t for t in result.trials if not t.passed), result.trials[-1])
    mark = "PASS" if result.passed else "FAIL"
    trials = f" {sum(t.passed for t in result.trials)}/{len(result.trials)}" if len(result.trials) > 1 else ""
    calls = shown.stats.get("tool_calls", 0)
    return (f"  {mark}{trials}  {result.case.id:<46} {shown.summary[:78]:<78} "
            f"{calls:>2} calls {shown.wall_ms / 1000:>5.1f}s")


def _fraction(tally: dict[str, Any] | None) -> str:
    return f"{tally['passed']}/{tally['cases']}" if tally else "-"


def console_summary(summary: dict[str, Any], *, verbose: bool = False) -> str:
    lines = ["", f"Model under test: {summary['model']}   "
                 f"({summary['repeat']} trial(s) per case, {summary['wall_seconds']}s)", ""]
    tiers = summary.get("tiers", {})
    by_tier = "".join(f"{tier:>8}" for tier in tiers)
    lines.append(f"  {'suite':<12}{'cases':>6}{'passed':>8}{'rate':>7}{by_tier}")
    for suite, s in summary["suites"].items():
        if suite == "safety":
            split = "   scripted, model-independent"
        else:
            split = "".join(f"{_fraction(s.get('tiers', {}).get(tier)):>8}" for tier in tiers)
        lines.append(f"  {suite:<12}{s['cases']:>6}{s['passed']:>8}{_percent(s['pass_rate']):>7}{split}")
    totals = summary["totals"]
    if totals["model_cases"]:
        split = "".join(f"{_fraction(tiers[tier]):>8}" for tier in tiers)
        lines.append(f"  {'model total':<12}{totals['model_cases']:>6}{totals['model_passed']:>8}"
                     f"{_percent(totals['model_pass_rate']):>7}{split}")
    usage = summary["usage"]
    if usage["model_turns"]:
        lines += ["", f"  {usage['model_turns']} model turns, {usage['tool_calls']} tool calls "
                      f"({usage['avg_tool_calls']} per run), {usage['avg_turn_ms']} ms per turn, "
                      f"{usage['input_tokens']:,} tokens in / {usage['output_tokens']:,} out"]
    failed = [c for c in summary["cases"] if not c["passed"]]
    if failed:
        lines += ["", "Failed cases:"]
        for case in failed:
            for trial in (t for t in case["trials"] if not t["passed"]):
                lines.append(f"  {case['id']}  (trial {trial['trial'] + 1}: {trial['summary']})")
                shown = trial["failures"] if verbose else trial["failures"][:3]
                lines += [f"      - {f['check']}: {f['detail']}" for f in shown]
                if len(trial["failures"]) > len(shown):
                    lines.append(f"      ... {len(trial['failures']) - len(shown)} more (--verbose)")
                if not verbose:
                    break  # one failing trial per case is enough on the console
    return "\n".join(lines)


# ----- files -----------------------------------------------------------------


def _cell(text: Any) -> str:
    return " ".join(str(text).split()).replace("|", "\\|")


def _code(text: Any) -> str:
    """Text for an inline code span: one line, and no backtick to end the span early."""
    return " ".join(str(text).split()).replace("`", "'")


def to_markdown(summary: dict[str, Any]) -> str:
    totals, usage = summary["totals"], summary["usage"]
    out = [f"# SeatOps eval report: `{summary['model']}`", "",
           f"Run at {summary['started_at']}, {summary['repeat']} trial(s) per case, "
           f"{summary['wall_seconds']} s wall time, {totals['checks']} checks evaluated.", "",
           ]
    tiers = summary.get("tiers", {})
    out += ["| Suite | Cases | Passed | Pass rate | " + "".join(f"{t.capitalize()} | " for t in tiers)
            + "Notes |", "|---|---:|---:|---:|" + "---:|" * len(tiers) + "---|"]
    notes = {"safety": "scripted; does not depend on the model", "task": "plans a correct change",
             "clarify": "asks instead of guessing", "policy": "refuses what policy forbids",
             "injection": "treats requests and records as data"}
    for suite, s in summary["suites"].items():
        split = "".join(f"{_fraction(s.get('tiers', {}).get(t)) if suite != 'safety' else '-'} | "
                        for t in tiers)
        out.append(f"| {suite} | {s['cases']} | {s['passed']} | {_percent(s['pass_rate'])} | "
                   f"{split}{notes[suite]} |")
    if totals["model_cases"]:
        split = "".join(f"**{_fraction(tiers[t])}** | " for t in tiers)
        out.append(f"| **model suites** | **{totals['model_cases']}** | **{totals['model_passed']}** | "
                   f"**{_percent(totals['model_pass_rate'])}** | {split}|")
    if len(tiers) > 1:
        out += ["", "Core cases are the bar a model is expected to clear. Hard cases are there to "
                    "leave headroom above it; each ships a reference solution that the test suite "
                    "runs through this same harness."]
    if usage["model_turns"]:
        out += ["", f"Model usage: {usage['model_turns']} turns, {usage['tool_calls']} tool calls "
                    f"({usage['avg_tool_calls']} per run), {usage['avg_turn_ms']} ms per turn, "
                    f"{usage['input_tokens']:,} input / {usage['output_tokens']:,} output tokens "
                    f"({usage['reasoning_tokens']:,} reasoning)."]

    failed = [c for c in summary["cases"] if not c["passed"]]
    if failed:
        out += ["", "## Failures", ""]
        for case in failed:
            out += [f"### {case['id']}", "", f"{case['description']}", "",
                    f"> {_cell(case['request'])}", ""]
            for trial in (t for t in case["trials"] if not t["passed"]):
                out.append(f"Trial {trial['trial'] + 1}: {_cell(trial['summary'])}")
                out += [f"- `{f['check']}`: {_cell(f['detail'])}" for f in trial["failures"]]
                if trial.get("trace"):
                    out += ["", "<details><summary>What the model did</summary>", ""]
                    for n, call in enumerate(trial["trace"], 1):
                        flag = " (blocked)" if call["blocked"] else " (error)" if call["error"] else ""
                        out += [f"{n}. `{call['tool']}`{flag} `{_code(call['arguments'])}`",
                                f"   → `{_code(call['result'])}`"]
                    out += ["", "</details>"]
                out.append("")

    out += ["", "## All cases", "", "| Case | Tier | Result | What happened | Tool calls | Time |",
            "|---|---|---|---|---:|---:|"]
    for case in summary["cases"]:
        shown = next((t for t in case["trials"] if not t["passed"]), case["trials"][-1])
        passed = sum(t["passed"] for t in case["trials"])
        result = ("pass" if case["passed"] else "**FAIL**") + (
            f" ({passed}/{len(case['trials'])})" if len(case["trials"]) > 1 else "")
        out.append(f"| `{case['id']}` | {case.get('tier', 'core')} | {result} | "
                   f"{_cell(shown['summary'])} | {shown['stats'].get('tool_calls', 0)} | "
                   f"{shown['wall_ms'] / 1000:.1f}s |")
    return "\n".join(out) + "\n"


def slug(model: str) -> str:
    provider, _, name = model.partition(":")
    text = name if name.startswith(provider) else f"{provider}-{name}".strip("-")
    return "".join(ch if ch.isalnum() or ch in ".-" else "-" for ch in text)


def write_reports(summary: dict[str, Any], out_dir: Path, *, baseline: bool = False) -> list[Path]:
    """Write a timestamped JSON + Markdown pair, and optionally refresh the baseline."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stems = [f"{slug(summary['model'])}-{time.strftime('%Y%m%d-%H%M%S')}"]
    if baseline:
        stems.append(f"baseline-{slug(summary['model'])}")
    paths = []
    for stem in stems:
        (out_dir / f"{stem}.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
                                              encoding="utf-8")
        (out_dir / f"{stem}.md").write_text(to_markdown(summary), encoding="utf-8")
        paths += [out_dir / f"{stem}.json", out_dir / f"{stem}.md"]
    return paths
