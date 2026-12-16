"""Fail CI when a change regresses measured performance or adds findings.

Compares two classified CSVs (baseline vs current -- same frozen schema,
no new artifact format):

* hard failure (exit 1): a row's complexity rank got worse, or a
  (file, function) row is newly tier0/tier2;
* advisory: wall-clock hotspot movement beyond --margin (timers are noisy
  and CI runners vary -- harden with --strict-time only on a pinned
  runner);
* unknown (never an improvement, never a pass-by-silence): a baseline row
  missing from the current run, or a row unmeasured on either side (both
  profiler lanes failed, or no complexity rank). Missing-from-current is
  indistinguishable from a legitimately deleted function, a scope/cap
  change between runs, and a truncated scan -- so it is reported as
  UNKNOWN, and trend consumers must treat any UNKNOWN as non-comparable;
* harness error (exit 2): unreadable input, a missing tier column, or a
  scan-scope mismatch (target_type/max_targets stamped in the preamble
  disagree -- cross-scope comparisons are refused, like cross-tier ones
  in provenance.check_compatible).

Rank improvements and resolved actionable findings are reported, never failures.
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import provenance as _provenance_mod  # noqa: E402
except Exception:  # standalone copy without siblings: scope meta unknown
    _provenance_mod = None  # type: ignore[assignment]

DEFAULT_MARGIN = 0.10  # same 10% as confirmation.KEEP_MARGIN

# Preamble keys that define the measurement scope. A baseline capped at
# 30 targets compared against an uncapped sweep diffs two different
# measurements; the per-row UNKNOWNs alone would understate that.
SCOPE_KEYS = ("target_type", "max_targets")


def read_preamble(path: str) -> dict:
    """Provenance/scope metadata from a CSV's `#` preamble ({} if none)."""
    if _provenance_mod is None:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return {}
    proven, _ = _provenance_mod.split_preamble(text)
    return proven


def scope_mismatches(first: dict, second: dict) -> list[str]:
    """Scope-key disagreements between two artifact preambles.

    Only keys declared on BOTH sides count -- an artifact stamped before
    scope metadata existed has unknown scope, which is reported honestly
    by the per-row UNKNOWNs rather than refused here.
    """
    out = []
    keys = SCOPE_KEYS
    for key in keys:
        a, b = first.get(key), second.get(key)
        if a is not None and b is not None and a != b:
            out.append(f"{key}: {a!r} vs {b!r}")
    return out


def _is_actionable(tier: str) -> bool:
    """Any mechanical tier0 or tier2 needs a human/merge decision.

    Prefix-based so future tier0_* tiers are covered without edits here.
    """
    return tier.startswith("tier0_") or tier == "tier2_algorithmic"


def read_rows(path: str) -> list[dict]:
    """Read a classified CSV, ignoring `#` preamble comment lines."""
    try:
        with open(path, newline="", encoding="utf-8") as f:
            raw = f.read()
    except OSError as exc:
        print(f"Error: cannot read '{path}': {exc}", file=sys.stderr)
        sys.exit(2)
    body = "\n".join(
        line for line in raw.splitlines() if not line.startswith("#"))
    reader = csv.DictReader(io.StringIO(body))
    if not reader.fieldnames or "tier" not in reader.fieldnames:
        print(f"Error: '{path}' has no 'tier' column -- not a classified "
              f"CSV (run classify_findings.py first)", file=sys.stderr)
        sys.exit(2)
    return list(reader)


def _rank(row: dict) -> int | None:
    try:
        return int((row.get("complexity_rank") or "").strip())
    except (ValueError, AttributeError):
        return None


def _time_us(row: dict) -> float | None:
    try:
        return float((row.get("total_hotspot_time_us") or "").strip())
    except (ValueError, AttributeError):
        return None


def _fully_unmeasured(row: dict) -> bool:
    """True when both profiler lanes failed (or errored empty) for *row*.

    Such a row carries no complexity rank evidence either -- comparing it
    against a measured counterpart would manufacture a verdict from noise.
    """
    return bool((row.get("big_o_error") or "").strip()
                and (row.get("line_profile_error") or "").strip())


def compare(baseline: list[dict], current: list[dict],
            margin: float = DEFAULT_MARGIN) -> dict:
    """Diff two classified row sets; pure function for tests and CLI."""
    base = {(r.get("file"), r.get("function")): r for r in baseline}
    cur = {(r.get("file"), r.get("function")): r for r in current}
    _fully = _fully_unmeasured
    _actionable = _is_actionable
    _rank_of = _rank
    _time_of = _time_us
    failures: list[str] = []
    advisories: list[str] = []
    improvements: list[str] = []
    unknowns: list[str] = []
    for key in sorted(set(base) | set(cur)):
        old, new = base.get(key), cur.get(key)
        label = f"{key[0]} :: {key[1]}"
        if old is None:
            if new is not None and _actionable(new.get("tier") or ""):
                failures.append(f"{label} is newly {new['tier']}")
            continue
        if new is None:
            # Missing != resolved: deletion, scope/cap change, and a
            # truncated scan look identical here. UNKNOWN, never an
            # improvement (trend comparability depends on this).
            unknowns.append(
                f"{label} missing from current run "
                f"(was tier={old.get('tier') or '?'}, "
                f"rank={old.get('complexity_rank') or '?'})")
            continue
        if _fully(old) or _fully(new):
            side = "baseline" if _fully(old) else "current"
            unknowns.append(
                f"{label} unmeasured in {side} run (both profiler lanes "
                f"failed); no comparison possible")
            continue
        old_rank, new_rank = _rank_of(old), _rank_of(new)
        if old_rank is None or new_rank is None:
            side = "baseline" if old_rank is None else "current"
            unknowns.append(
                f"{label} complexity rank unmeasured in {side} run; "
                f"no comparison possible")
            continue
        if old_rank >= 0 and new_rank > old_rank:
            failures.append(
                f"{label} complexity rank {old_rank} -> {new_rank} "
                f"({old.get('empirical_big_o', '?')} -> "
                f"{new.get('empirical_big_o', '?')})")
        elif new_rank < old_rank:
            improvements.append(
                f"{label} complexity rank {old_rank} -> {new_rank}")
        old_tier = old.get("tier") or ""
        new_tier = new.get("tier") or ""
        if _actionable(new_tier) and old_tier != new_tier:
            failures.append(f"{label} entered {new_tier} (was {old_tier})")
        old_t, new_t = _time_of(old), _time_of(new)
        if old_t and new_t and old_t > 0:
            drift = (new_t - old_t) / old_t
            if drift > margin:
                advisories.append(
                    f"{label} hotspot {old_t:.1f}us -> {new_t:.1f}us "
                    f"(+{100 * drift:.0f}%, margin {100 * margin:.0f}%)")
    return {"failures": failures, "advisories": advisories,
            "improvements": improvements, "unknowns": unknowns}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Fail when classified findings regress vs a baseline.",
    )
    parser.add_argument("--baseline", required=True,
                        help="Baseline classified CSV.")
    parser.add_argument("--current", required=True,
                        help="Current classified CSV.")
    parser.add_argument("--margin", type=float, default=DEFAULT_MARGIN,
                        help="Relative hotspot drift flagging threshold "
                        f"(default: {DEFAULT_MARGIN}).")
    parser.add_argument("--strict-time", action="store_true",
                        help="Promote wall-time advisories to failures "
                        "(same-runner only; timers are noisy).")
    args = parser.parse_args(argv)

    mismatches = scope_mismatches(read_preamble(args.baseline),
                                  read_preamble(args.current))
    if mismatches:
        print("Error: scan-scope mismatch -- baselines measured under "
              "different scopes are not comparable (" +
              "; ".join(mismatches) + "). Re-measure both sides with the "
              "same --target-type/--max-targets.", file=sys.stderr)
        sys.exit(2)
    result = compare(read_rows(args.baseline), read_rows(args.current),
                     margin=args.margin)
    for line in result["improvements"]:
        print(f"IMPROVED: {line}")
    for line in result.get("unknowns", []):
        print(f"UNKNOWN: {line}")
    for line in result["advisories"]:
        print(f"{'FAIL' if args.strict_time else 'ADVISORY'}: {line}")
    for line in result["failures"]:
        print(f"FAIL: {line}")
    if result["failures"] or (args.strict_time and result["advisories"]):
        print(f"{len(result['failures'])} blocking regression(s).")
        sys.exit(1)
    print("No blocking regressions.")


if __name__ == "__main__":
    main()
