"""Generate a baseline assessment report as CSV — no LLM step required.

`run_big_o.py` and `run_line_profile.py` print human-readable text that an
agent then has to read and transcribe into `baseline_report_template.md`.
This script instead calls the same underlying profiling functions directly
and writes one CSV row per (file, function) target, pre-sorted most-to-least
severe using the same `severity.py` ranking the scripts already use. Nothing
here is written by an LLM — the numbers are the report.

Usage mirrors run_big_o.py / run_line_profile.py's multi-target flags:

    python3 generate_baseline_csv.py --target-type file --file <path>
    python3 generate_baseline_csv.py --target-type repo --repo . --output report.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import provenance as provenance_mod  # noqa: E402
from profilers import (
    run_big_o,  # noqa: E402
    run_line_profile,  # noqa: E402
    severity,  # noqa: E402
    target_resolution,  # noqa: E402
)

try:
    import harness_store as _harness_store_mod  # noqa: E402
except Exception:  # standalone copy without the harness store: probe-only
    _harness_store_mod = None  # type: ignore[assignment]

FIELDNAMES = [
    "rank",
    "severity",
    "file",
    "function",
    "empirical_big_o",
    "complexity_rank",
    "big_o_error",
    "total_hits",
    "total_hotspot_time_us",
    "top_hotspot_pct_time",
    "top_hotspot_line",
    "top_hotspot_source",
    "line_profile_error",
]


def _input_record(file_path: str, func_name: str, probe_log: dict | None) -> dict:
    """One sidecar entry describing how a row's Big-O input was produced."""
    record = {"file": file_path, "function": func_name, "provenance": None,
              "shape_desc": "", "min_n": 0, "max_n": 0, "n_measures": 0,
              "residuals": None, "harness_refused": None,
              "harness_manifest_sha": None}
    if probe_log:
        record.update({k: probe_log.get(k, record[k]) for k in record if k in probe_log})
        record["provenance"] = probe_log.get("provenance")
        record["residuals"] = probe_log.get("residuals")
    return record


def _profile_big_o_field(
    file_path: str, func_name: str, module_cache: dict, args,
    input_records: list | None = None,
) -> dict:
    """Run Big-O on one target, returning the CSV-relevant fields only.

    When *input_records* is given, appends a sidecar entry describing how
    the input was produced (provenance None on failure) -- the CSV itself
    is unchanged (FIELDNAMES frozen).
    """
    def _record(probe_log):
        if input_records is not None:
            merged = dict(probe_log or {})
            merged.update(harness_meta)
            input_records.append(
                _input_record(file_path, func_name, merged or None))

    harness_meta: dict = {}
    if file_path not in module_cache:
        try:
            module_cache[file_path] = run_big_o.load_module(file_path)
        except Exception as exc:  # a target's own import errors are data, not a crash
            module_cache[file_path] = exc
    module = module_cache[file_path]

    if isinstance(module, Exception):
        _record(None)
        return {
            "empirical_big_o": "", "complexity_rank": severity.UNKNOWN_RANK,
            "big_o_error": str(module),
        }

    target_func = getattr(module, func_name, None)
    if target_func is None:
        _record(None)
        return {
            "empirical_big_o": "", "complexity_rank": severity.UNKNOWN_RANK,
            "big_o_error": f"Function '{func_name}' not found in '{file_path}'.",
        }

    # Saved-harness lane (opt-in via committed .perf-gate/harnesses/ +
    # trust gate): verified builder/spec supplies the adapter; any
    # refusal or bad fit falls through to the probe search below.
    if _harness_store_mod is not None and not getattr(args, "no_harnesses", False):
        h_adapter = None
        try:
            h_adapter, _h_desc, h_sha = _harness_store_mod.adapter_for(
                file_path, func_name, module, target_func,
                harness_dir=getattr(args, "harness_dir", None),
                trusted=getattr(args, "trust_harnesses", False))
            if h_adapter is not None and h_sha:
                harness_meta["harness_manifest_sha"] = h_sha
        except _harness_store_mod.HarnessRefused as exc:
            harness_meta["harness_refused"] = str(exc)
        except Exception as exc:  # harness bugs never poison the row
            harness_meta["harness_refused"] = f"harness-error: {exc}"
        if h_adapter is not None:
            try:
                _ratio = _harness_store_mod.time_ratio(h_adapter)
            except Exception:
                _ratio = None
            _prev_prov = getattr(target_func, "__big_o_provenance__", None)
            h_best = h_rank = h_rank2 = None
            h_log: dict = {}
            try:
                target_func.__big_o_provenance__ = "harness"
                h_best, _h_fit = run_big_o.profile_big_o(
                    target_func, min_n=args.min_n, max_n=args.max_n,
                    n_measures=args.n_measures, n_timings=args.n_timings,
                    n_repeats=args.n_repeats,
                    timeout=getattr(args, "timeout", None), probe_log=h_log,
                    adapter=h_adapter)
                h_rank = severity.complexity_rank(h_best)
                h_rank2 = h_rank
                h_best2, _h_fit2 = run_big_o.profile_big_o(
                    target_func, min_n=args.min_n * 2, max_n=args.max_n,
                    n_measures=args.n_measures, n_timings=args.n_timings,
                    n_repeats=args.n_repeats,
                    timeout=getattr(args, "timeout", None), probe_log={},
                    adapter=h_adapter)
                h_rank2 = severity.complexity_rank(h_best2)
                if not _harness_store_mod.fits_consistent(h_rank, h_rank2):
                    # One disagreement can be window noise on micro
                    # fits: a third run breaks the tie (majority of
                    # pairwise agreements wins).
                    h_best3, _h_fit3 = run_big_o.profile_big_o(
                        target_func, min_n=args.min_n, max_n=args.max_n,
                        n_measures=args.n_measures, n_timings=args.n_timings,
                        n_repeats=args.n_repeats,
                        timeout=getattr(args, "timeout", None), probe_log={},
                        adapter=h_adapter)
                    h_rank3 = severity.complexity_rank(h_best3)
                    _fc = _harness_store_mod.fits_consistent
                    if not (_fc(h_rank, h_rank3) or _fc(h_rank2, h_rank3)):
                        raise ValueError(
                            f"fit ranks disagree across windows: "
                            f"{h_rank}/{h_rank2}/{h_rank3}")
            except Exception as exc:
                harness_meta["harness_refused"] = f"harness-error: {exc}"
                h_adapter = None
            finally:
                if _prev_prov is None:
                    try:
                        del target_func.__big_o_provenance__
                    except AttributeError:
                        pass
                else:
                    target_func.__big_o_provenance__ = _prev_prov
            if h_adapter is not None:
                _consistent = _harness_store_mod.fits_consistent(h_rank, h_rank2)
                _flat = _ratio is not None and _ratio < 1.05
                if not _consistent or (_flat and h_best != "Constant"):
                    harness_meta["harness_refused"] = "bad-fit"
                else:
                    _record(h_log)
                    return {"empirical_big_o": h_best,
                            "complexity_rank": h_rank, "big_o_error": ""}

    probe_log: dict = {}
    try:
        best_fit, _fitted = run_big_o.profile_big_o(
            target_func, min_n=args.min_n, max_n=args.max_n, n_measures=args.n_measures,
            n_timings=args.n_timings, n_repeats=args.n_repeats,
            timeout=getattr(args, "timeout", None), probe_log=probe_log,
        )
    except Exception as exc:
        if "synthetic call failed" in str(exc) and _llm_spend(args):
            try:
                return _llm_fallback_row(
                    file_path, func_name, target_func, str(exc), args,
                    input_records)
            except LlmFallbackExhausted as triaged:
                _record(None)  # triage verdict annotated onto the error row
                return {
                    "empirical_big_o": "", "complexity_rank": severity.UNKNOWN_RANK,
                    "big_o_error": str(triaged),
                }
            except Exception:
                pass  # fall through to the deterministic error row below
        _record(None)
        return {
            "empirical_big_o": "", "complexity_rank": severity.UNKNOWN_RANK,
            "big_o_error": str(exc),
        }

    _record(probe_log)
    rank = severity.complexity_rank(best_fit)
    return {"empirical_big_o": best_fit, "complexity_rank": rank, "big_o_error": ""}


def _llm_spend(args) -> bool:
    """Consume one LLM-harness budget unit; False when the lane is off/exhausted."""
    remaining = getattr(args, "llm_budget", 0) or 0
    if not getattr(args, "llm_harness", False) or remaining <= 0:
        return False
    try:
        args.llm_budget = remaining - 1
    except (AttributeError, TypeError):
        return False
    return True


def _llm_fallback_row(file_path: str, func_name: str, target_func,
                      synthetic_error: str, args, input_records) -> dict:
    """Run one target through the LLM-harness lane (raises on any failure).

    Only reached after deterministic synthesis failed: asks the model for a
    validated ``build_input`` and re-runs the fit with it. A triage verdict
    (NEEDS-RESOURCE) keeps the original error row but annotates it, so the
    row stays actionable without spending more budget.
    """
    import llm_harness as llm_harness_mod  # noqa: E402

    backend = getattr(args, "llm_backend", "ollama")
    try:
        llm_harness_mod.check_backend(backend, timeout=10.0)
    except llm_harness_mod.LlmBackendUnreachable:
        args.llm_harness = False  # one failed preflight disables the lane
        raise
    try:
        outcome = llm_harness_mod.propose_and_validate(
            file_path, func_name, synthetic_error, backend=backend,
            model=getattr(args, "llm_model", None) or None,
            timeout=getattr(args, "llm_timeout", None) or None,
            cache={}, cache_path=getattr(args, "llm_cache", None) or None,
        )
    except llm_harness_mod.LlmNeedsResource as exc:
        if input_records is not None:
            input_records.append(_input_record(file_path, func_name, {
                "provenance": "llm-assisted",
                "shape_desc": f"needs-resource: {str(exc)[:120]}"}))
        raise LlmFallbackExhausted(
            f"{synthetic_error} [llm-harness triage: {exc}]")
    adapter = llm_harness_mod.bind_adapter(outcome["build_fn"], target_func)
    probe_log: dict = {}
    best_fit, _fitted = run_big_o.profile_big_o(
        target_func, min_n=args.min_n, max_n=args.max_n, n_measures=args.n_measures,
        n_timings=args.n_timings, n_repeats=args.n_repeats,
        timeout=getattr(args, "timeout", None), probe_log=probe_log,
        adapter=adapter,
    )
    if input_records is not None:
        input_records.append(_input_record(file_path, func_name, probe_log))
    rank = severity.complexity_rank(best_fit)
    return {"empirical_big_o": best_fit, "complexity_rank": rank, "big_o_error": ""}


class LlmFallbackExhausted(Exception):
    """Internal: LLM lane done, keep the (annotated) deterministic error row."""


def _profile_line_field(file_path: str, func_name: str, timeout: float | None = None) -> dict:
    """Run line-profiling on one target, returning the CSV-relevant fields only."""
    try:
        func = run_line_profile.load_function(file_path, func_name)
    except Exception as exc:  # a target's own import errors are data, not a crash
        return {
            "total_hits": 0, "total_hotspot_time_us": 0.0, "top_hotspot_pct_time": 0.0,
            "top_hotspot_line": "", "top_hotspot_source": "", "line_profile_error": str(exc),
        }

    stats = run_line_profile.compute_line_stats(func, timeout=timeout)
    if stats.get("error"):
        return {
            "total_hits": 0, "total_hotspot_time_us": 0.0, "top_hotspot_pct_time": 0.0,
            "top_hotspot_line": "", "top_hotspot_source": "", "line_profile_error": stats["error"],
        }

    hotspots = stats["hotspots"]
    total_time_us = sum(h["time_us"] for h in hotspots)
    top = hotspots[0] if hotspots else None
    return {
        "total_hits": stats["total_hits"],
        "total_hotspot_time_us": round(total_time_us, 2),
        "top_hotspot_pct_time": top["pct_time"] if top else 0.0,
        "top_hotspot_line": top["line"] if top else "",
        "top_hotspot_source": top["source"].strip()[:200] if top else "",
        "line_profile_error": "",
    }


def _build_one_row(
    file_path: str, func_name: str, module_cache: dict, args,
    input_records: list | None = None,
) -> dict:
    """Profile one pair into a CSV-ready row (no rank; caller assigns it)."""
    row = {"file": file_path, "function": func_name}
    row.update(_profile_big_o_field(file_path, func_name, module_cache, args, input_records))
    row.update(_profile_line_field(file_path, func_name, getattr(args, "timeout", None)))
    row["severity"] = severity.severity_label(row["complexity_rank"])
    return row


def build_rows(
    pairs: list[tuple[str, str]], args, input_records: list | None = None,
) -> list[dict]:
    """Profile every (file, func) pair and return CSV-ready rows, unsorted."""
    module_cache: dict = {}
    return [_build_one_row(f, fn, module_cache, args, input_records) for f, fn in pairs]


def sidecar_path(csv_path: str) -> str:
    """Path of the input-provenance sidecar accompanying *csv_path*."""
    if csv_path.endswith(".csv"):
        return csv_path[: -len(".csv")] + ".inputs.json"
    return csv_path + ".inputs.json"


def _error_bucket(msg: str) -> str:
    """Coarse failure-reason bucket for one profiler error string (P5).

    Buckets are deliberately coarse: the point is a triage tally (how many
    targets need harnesses vs hit entry-point shapes vs timed out), not a
    per-row diagnosis -- the row already carries the full message.
    """
    low = (msg or "").strip().split("\n")[0].lower()
    if not low:
        return ""
    if "but 1 was given" in low or "but 2 were given" in low:
        return "entry-point shape (module main fired under the profiler)"
    if "takes no arguments" in low or "takes 0 positional" in low:
        return "no size parameter (zero-arg entry point)"
    if "synthetic call failed" in low:
        return "synthetic-input synthesis failed"
    if "missing" in low and "positional argument" in low:
        return "multi-arg, no defaults (needs harness)"
    if "expected str" in low or "os.pathlike" in low or "string indices" in low:
        return "domain-typed argument (needs harness)"
    if "timed out" in low or "timeout" in low:
        return "measurement timeout"
    if "import" in low or "no module named" in low:
        return "target import failure"
    return (msg or "").strip().split("\n")[0][:100]


def coverage_summary(rows: list[dict]) -> dict:
    """Triage tally over finished rows: measured vs unmeasured + reasons.

    A row counts as measured when at least one lane produced evidence
    (Big-O fit or line hotspots). Both lanes failed = unmeasured. The
    summary travels on stderr (never stdout -- stdout is the CSV) and in
    the sidecar meta, so a 60%-unmeasurable scan like the one that
    motivated it reads as a coverage failure, never silence.
    """
    from collections import Counter as _Counter
    reasons: _Counter = _Counter()
    measured = big_o_failed = line_failed = both_failed = 0
    for row in rows:
        bo_err = row.get("big_o_error", "") or ""
        lp_err = row.get("line_profile_error", "") or ""
        if not bo_err or not lp_err:
            measured += 1
        if bo_err and lp_err:
            both_failed += 1
        elif bo_err:
            big_o_failed += 1
        elif lp_err:
            line_failed += 1
        for err in (bo_err, lp_err):
            bucket = _error_bucket(err)
            if bucket:
                reasons[bucket] += 1
    return {
        "targets": len(rows),
        "measured": measured,
        "unmeasured": len(rows) - measured,
        "big_o_only_failed": big_o_failed,
        "line_only_failed": line_failed,
        "both_lanes_failed": both_failed,
        "top_failure_reasons": [
            {"reason": reason, "count": count}
            for reason, count in reasons.most_common(5)
        ],
    }


def format_coverage(summary: dict) -> list[str]:
    """Human-readable `# coverage:` lines for stderr."""
    lines = [
        f"# coverage: {summary['targets']} targets, {summary['measured']} measured, "
        f"{summary['unmeasured']} unmeasured "
        f"(big-o-only failed: {summary['big_o_only_failed']}, "
        f"line-only failed: {summary['line_only_failed']}, "
        f"both failed: {summary['both_lanes_failed']})"
    ]
    for entry in summary["top_failure_reasons"]:
        lines.append(f"# coverage reason: {entry['count']}x {entry['reason']}")
    return lines


def write_sidecar(path: str, records: list[dict], meta: dict | None = None) -> None:
    """Write input-provenance records beside a finished CSV (never mid-run)."""
    payload: dict = {"generated_by": "generate_baseline_csv", "rows": records}
    if meta:
        payload.update(meta)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)


def sort_rows(rows: list[dict]) -> list[dict]:
    """Sort most-to-least severe: complexity rank, then total hotspot time."""
    rows.sort(
        key=lambda r: severity.hotspot_sort_key(r["complexity_rank"], r["total_hotspot_time_us"]),
        reverse=True,
    )
    for i, row in enumerate(rows, start=1):
        row["rank"] = i
    return rows


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Generate a baseline assessment CSV directly from profiling data. "
            "Rows stream in resolution order (rank = emission order); order "
            "by severity when reporting."
        ),
    )
    parser.add_argument(
        "--target-type",
        choices=["function", "file", "files", "commit", "repo"],
        default="function",
        help="Scope to profile — same semantics as run_big_o.py / run_line_profile.py.",
    )
    parser.add_argument("--file", help="Path to Python file (target-type: function, file).")
    parser.add_argument("--func", help="Target function name (target-type: function).")
    parser.add_argument(
        "--files", action="append", help="Python file path (target-type: files; repeatable).",
    )
    parser.add_argument("--commit", help="Git commit-ish to scope to (target-type: commit).")
    parser.add_argument(
        "--repo", default=".", help="Repository root (target-type: commit, repo; default: '.').",
    )
    parser.add_argument(
        "--max-targets", type=int, default=30,
        help="Safety cap on resolved (file, func) pairs (default: 30; 0 disables the cap).",
    )
    parser.add_argument(
        "--min-n", type=int, default=100, help="Minimum Big-O input size (default: 100).",
    )
    parser.add_argument(
        "--max-n", type=int, default=10000, help="Maximum Big-O input size (default: 10000).",
    )
    parser.add_argument(
        "--n-measures", type=int, default=8, help="Number of Big-O measurements (default: 8).",
    )
    parser.add_argument(
        "--n-timings", type=int, default=5,
        help=(
            "Timer samples kept (minimum) per measurement (default: 5). Raise this to "
            "reduce classification noise on fast, low-variance functions."
        ),
    )
    parser.add_argument(
        "--n-repeats", type=int, default=1,
        help="Calls to func summed per measurement (default: 1); raise for very fast functions.",
    )
    parser.add_argument(
        "--timeout", type=float, default=120.0,
        help=(
            "Per-target execution budget in seconds (default: 120). A target that "
            "exceeds it is reported as an error row instead of hanging the run."
        ),
    )
    parser.add_argument(
        "--output", default=None, help="Write CSV to this path instead of stdout.",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="List resolved targets and exit before importing or calling anything "
        "(no CSV or sidecar is written).",
    )
    parser.add_argument(
        "--llm-harness", action="store_true",
        help="Opt-in: when deterministic input synthesis fails for a target, "
        "ask a small model for a validated build_input snippet "
        "(scripts/llm_harness.py) before recording the error row. Off by "
        "default; the deterministic path is untouched.",
    )
    parser.add_argument(
        "--llm-backend", choices=["ollama", "openrouter"], default="ollama",
        help="Model backend for --llm-harness (default: ollama; openrouter "
        "needs OPENROUTER_API_KEY).",
    )
    parser.add_argument(
        "--llm-model", default=None,
        help="Model id (defaults to a small instruct model per backend).",
    )
    parser.add_argument(
        "--llm-budget", type=int, default=5,
        help="Max targets per run that may spend an LLM call (default: 5).",
    )
    parser.add_argument(
        "--llm-timeout", type=float, default=60.0,
        help="Seconds per model call and proposal validation (default: 60).",
    )
    parser.add_argument(
        "--llm-cache", default=None,
        help="JSON response-cache path shared by LLM proposals (default: none).",
    )
    parser.add_argument(
        "--harness-dir", default=None,
        help="Saved-harness directory override (default: auto-discover "
        ".perf-gate/harnesses/ at the target repo root when present).",
    )
    parser.add_argument(
        "--no-harnesses", action="store_true",
        help="Disable saved-harness replay entirely (probe search only).",
    )
    parser.add_argument(
        "--trust-harnesses", action="store_true",
        help="Trust committed .perf-gate/harnesses/ builders/specs for "
        "replay (required for both tiers; Tier B also needs per-entry "
        "approved:true). Equivalent env: PERF_GATE_TRUST_HARNESSES=1.",
    )
    args = parser.parse_args(argv)

    if args.target_type == "function":
        if not args.file or not args.func:
            print("Error: target-type 'function' requires --file and --func", file=sys.stderr)
            sys.exit(2)
        pairs = [(args.file, args.func)]
    else:
        try:
            pairs = target_resolution.resolve_targets(
                args.target_type, file=args.file, files=args.files,
                commit=args.commit, repo=args.repo,
            )
        except target_resolution.TargetResolutionError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)

    resolved_targets = len(pairs)
    if args.max_targets <= 0:
        truncated = False  # 0 (or negative) disables the count cap entirely;
        # the per-target --timeout budget remains the guard rail.
    else:
        truncated = len(pairs) > args.max_targets
        pairs = pairs[: args.max_targets]
    if truncated:
        print(
            f"Warning: truncated to --max-targets={args.max_targets}; more targets were resolved",
            file=sys.stderr,
        )
    if args.dry_run:
        print(target_resolution.format_target_listing(
            args.target_type, pairs, args.max_targets, truncated))
        return

    # NOTE: rows stream below (no sort_rows): every completed row is
    # written and flushed immediately, so an interrupted multi-hour scan
    # keeps everything measured so far instead of losing it all. `rank` is
    # therefore emission order, not severity order -- sort explicitly with
    # sort_rows() (still exported) or order agent-side when reporting.

    # Scope the provenance commit to the MEASURED tree, never the CWD:
    # repo/commit scans use the scanned root, file scans use the file.
    if args.target_type in ("repo", "commit"):
        provenance_path = args.repo
    elif args.target_type == "files" and args.files:
        try:
            provenance_path = os.path.commonpath(
                [os.path.abspath(f) for f in args.files]
            )
        except ValueError:
            provenance_path = args.files[0]  # e.g. different drives: use first file
    elif pairs:
        provenance_path = pairs[0][0]
    else:
        provenance_path = None

    out = open(args.output, "w", newline="", encoding="utf-8") if args.output else sys.stdout
    try:
        # Provenance preamble (W7): `# key=value` lines above the header so
        # consumers can refuse stale/incompatible artifacts. FIELDNAMES itself
        # is unchanged -- plain csv readers must skip leading `#` lines.
        provenance = provenance_mod.current_provenance(path=provenance_path)
        # Scan scope is comparability metadata (UX-R02/G4): a baseline
        # capped at 30 targets compared against an uncapped sweep is not
        # the same measurement. Stamp it so regression_gate can refuse
        # cross-scope comparisons instead of diffing different scopes.
        provenance["target_type"] = str(args.target_type)
        provenance["max_targets"] = str(args.max_targets)
        provenance["targets_resolved"] = str(resolved_targets)
        provenance["targets_measured"] = str(len(pairs))
        _fmt_preamble = provenance_mod.format_preamble
        for line in _fmt_preamble(provenance):
            out.write(line + "\n")
        writer = csv.DictWriter(out, fieldnames=FIELDNAMES)
        writer.writeheader()
        out.flush()
        module_cache: dict = {}
        input_records: list[dict] = []
        started = time.time()
        streamed_rows: list[dict] = []
        _build_row = _build_one_row
        for i, (file_path, func_name) in enumerate(pairs, start=1):
            row = _build_row(file_path, func_name, module_cache, args, input_records)
            row["rank"] = i
            writer.writerow(row)
            out.flush()
            streamed_rows.append(row)
        coverage = coverage_summary(streamed_rows)
        _fmt_cov = format_coverage
        _stderr = sys.stderr
        for line in _fmt_cov(coverage):
            print(line, file=_stderr)
        if args.output:
            # Sidecar (never a column: FIELDNAMES stays frozen). Written
            # once at completion -- an interrupted run keeps its streamed
            # CSV rows; the report then labels provenance "unknown".
            write_sidecar(sidecar_path(args.output), input_records, meta={
                "targets": len(pairs),
                "started_unix": started,
                "finished_unix": time.time(),
                "coverage": coverage,
                "scope": {
                    "target_type": args.target_type,
                    "max_targets": args.max_targets,
                    "targets_resolved": resolved_targets,
                    "truncated": truncated,
                },
            })
    finally:
        if args.output:
            out.close()


if __name__ == "__main__":
    main()
