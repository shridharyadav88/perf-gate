"""Fail CI when a change regresses measured performance or adds findings.

Compares two classified CSVs (baseline vs current -- same frozen schema,
no new artifact format):

* hard failure (exit 1): a row's complexity rank got worse (unless both
  fitted times are sub-millisecond at n=1000 -- a suspected fit flap,
  which advises instead), or a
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
import math
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import provenance as _provenance_mod  # noqa: E402
except Exception:  # standalone copy without siblings: scope meta unknown
    _provenance_mod = None  # type: ignore[assignment]
try:
    import confirmation as _confirmation_mod  # noqa: E402
    from profilers import run_big_o as _bigrun_mod  # noqa: E402
    from profilers import target_resolution as _target_mod  # noqa: E402
except Exception:  # standalone copy: --confirm-rank unavailable
    _confirmation_mod = _bigrun_mod = _target_mod = None  # type: ignore[assignment]

DEFAULT_MARGIN = 0.10  # same 10% as confirmation.KEEP_MARGIN

# Rank-flap floor (microseconds at n=1000): when BOTH fitted times are
# below this, a rank change between runs is timer/fit noise at
# sub-millisecond scale (2026-12-21 trend: an unchanged file flapped
# Constant -> Linear on a 0.5ms fit), so it advises instead of failing.
_FLAP_FLOOR_US = 1000.0
_FLAP_N = 1000

# Drift bucketing: when at least this many hotspot advisories pile up in
# one direction, the pattern is machine/load drift between runs (whole-
# repo trend runs, 2026-12-21: 49 advisories all upward +10..30%), not
# per-function regressions. The rows are preserved under
# ``drift_advisories``; the advisories list carries one summary line.
_DRIFT_MIN_ROWS = 20
_DRIFT_DOMINANCE = 0.8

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


def _fit_time_us_at(text: str, n: int = _FLAP_N) -> float | None:
    """Evaluate a fitted-time equation (``time = a + b*n (sec)``) at *n*.

    Handles the shapes the Big-O lane emits -- constant, ``*n``,
    ``*log(n)``, ``*n^2``/``*n**2`` terms -- returning microseconds, or
    ``None`` when the text is not a parseable equation (callers then
    keep the conservative verdict).
    """
    if not text or "=" not in text:
        return None
    eq = text.split("=", 1)[1].strip()
    if eq.endswith("(sec)"):
        eq = eq[:-5].strip()
    eq = eq.replace(" ", "")
    _log = math.log
    _log_bare = ("log(n)", "+log(n)")
    _n_bare = ("n", "+n", "-n")
    _signs = "+-"
    _exp_markers = "Ee"
    # Split into signed terms; a +/- right after E/e is an exponent sign,
    # not a term boundary (e.g. ``1.3E-07*n``).
    terms = []
    start = 0
    for i, ch in enumerate(eq):
        if ch in _signs and i > start and eq[i - 1] not in _exp_markers:
            terms.append(eq[start:i])
            start = i
    terms.append(eq[start:])
    total = 0.0
    for term in terms:
        if not term or term in _signs:
            continue
        try:
            if "log(n)" in term and "*n" in term.replace("log(n)", ""):
                # n*log(n) term, e.g. ``1.8E-06*n*log(n)``.
                coef = term.replace("log(n)", "").rstrip("*")
                if coef in _n_bare:
                    total += (-1.0 if coef == "-n" else 1.0) * n * _log(n)
                else:
                    total += float(coef[:-2] if coef.endswith("*n") else coef) \
                        * n * _log(n)
            elif "log(n)" in term:
                if term in _log_bare:
                    total += _log(n)
                elif term == "-log(n)":
                    total -= _log(n)
                else:
                    coef = term.replace("log(n)", "").rstrip("*")
                    total += float(coef) * _log(n)
            elif "n^2" in term or "n**2" in term:
                coef = term.replace("n**2", "").replace("n^2", "").rstrip("*")
                total += (float(coef) if coef and coef not in _signs else 1.0) * n * n
            elif term.endswith("*n"):
                coef = term[:-2]
                total += (float(coef) if coef and coef not in _signs else 1.0) * n
            elif term in _n_bare:
                total += float(n) if term != "-n" else -float(n)
            else:
                total += float(term)
        except ValueError:
            return None
    return total * 1e6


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
    _fit_us = _fit_time_us_at
    _flap_floor = _FLAP_FLOOR_US
    _flap_n = _FLAP_N
    _drift_min = _DRIFT_MIN_ROWS
    _drift_dom = _DRIFT_DOMINANCE
    failures: list[str] = []
    advisories: list[str] = []
    drift_lines: list[str] = []
    drift_values: list[float] = []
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
            old_us = _fit_us(old.get("empirical_big_o") or "")
            new_us = _fit_us(new.get("empirical_big_o") or "")
            if old_us is not None and new_us is not None \
                    and max(old_us, new_us) < _flap_floor:
                advisories.append(
                    f"{label} complexity rank {old_rank} -> {new_rank} "
                    f"suspected flap (sub-ms fits at n={_flap_n}: "
                    f"{old_us:.0f}us -> {new_us:.0f}us; "
                    f"{old.get('empirical_big_o', '?')} -> "
                    f"{new.get('empirical_big_o', '?')})")
            elif old_us is not None and new_us is not None \
                    and new_us <= old_us:
                advisories.append(
                    f"{label} complexity rank {old_rank} -> {new_rank} "
                    f"but fitted time at n={_flap_n} did not worsen "
                    f"({old_us:.0f}us -> {new_us:.0f}us); suspected "
                    f"fit-shape artifact ({old.get('empirical_big_o', '?')} -> "
                    f"{new.get('empirical_big_o', '?')})")
            else:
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
                drift_values.append(drift)
                drift_lines.append(
                    f"{label} hotspot {old_t:.1f}us -> {new_t:.1f}us "
                    f"(+{100 * drift:.0f}%, margin {100 * margin:.0f}%)")
    summary = None
    if len(drift_values) >= _drift_min:
        up = [d for d in drift_values if d > 0]
        down = [d for d in drift_values if d < 0]
        dominant, direction = (up, "upward") if len(up) >= len(down) \
            else (down, "downward")
        share = len(dominant) / len(drift_values)
        if share >= _drift_dom:
            ordered = sorted(dominant)
            mid = len(ordered) // 2
            median = ordered[mid] if len(ordered) % 2 \
                else (ordered[mid - 1] + ordered[mid]) / 2
            summary = (
                f"SUSPECT-DRIFT: {len(drift_values)} hotspot advisories "
                f"are {100 * share:.0f}% {direction} "
                f"(median {100 * median:+.0f}%) -- uniform drift across "
                f"unrelated rows suggests machine/load drift between "
                f"runs, not per-function regressions; per-row hotspot "
                f"advisories suppressed (see drift_advisories)")
    advisories.extend(drift_lines if summary is None else [summary])
    result = {"failures": failures, "advisories": advisories,
              "improvements": improvements, "unknowns": unknowns}
    if summary is not None:
        result["suspect_drift"] = summary
        result["drift_advisories"] = drift_lines
    return result


def _rank_failure_keys(baseline: list[dict], current: list[dict]) -> list:
    """(file, function) keys whose rank worsening ``compare`` FAILs on.

    Mirrors compare()'s rank branch (flap and fit-non-worsening cases
    excluded) so --confirm-rank re-measures exactly the blocking rows.
    """
    _fully = _fully_unmeasured
    _rank_of = _rank
    _fit_us = _fit_time_us_at
    _floor = _FLAP_FLOOR_US
    base = {(r.get("file"), r.get("function")): r for r in baseline}
    cur = {(r.get("file"), r.get("function")): r for r in current}
    keys = []
    for key in sorted(set(base) & set(cur)):
        old, new = base[key], cur[key]
        if _fully(old) or _fully(new):
            continue
        old_rank, new_rank = _rank_of(old), _rank_of(new)
        if old_rank is None or new_rank is None \
                or old_rank < 0 or new_rank <= old_rank:
            continue
        old_us = _fit_us(old.get("empirical_big_o") or "")
        new_us = _fit_us(new.get("empirical_big_o") or "")
        if old_us is not None and new_us is not None \
                and (max(old_us, new_us) < _floor or new_us <= old_us):
            continue
        keys.append(key)
    return keys


def _rank_lines_for(failures: list[str], label: str) -> list[str]:
    prefix = f"{label} complexity rank"
    return [line for line in failures if line.startswith(prefix)]


def _drop_lines(failures: list[str], lines: list[str]) -> None:
    for line in lines:
        failures.remove(line)


def _confirm_one(key, base_sha: str, margin: float) -> tuple[bool, str]:
    """ABAB re-measure of one rank-worsened function, base vs current.

    Base source comes from ``git show <base_sha>:<relpath>`` (the CSV
    preamble commit); input is scaled n=1000 via the Big-O adapter both
    sides accept. Returns (confirmed_worse, detail). Raises on any
    setup failure -- callers keep the FAIL then.
    """
    _decide = _confirmation_mod.decide_keep
    _load = _target_mod.load_module_at_path
    _now = time.perf_counter
    fname, func_name = key
    path = Path(fname)
    root = rel = None
    cur_dir = path.parent
    while True:
        if (cur_dir / ".git").exists():
            root, rel = str(cur_dir), str(path.relative_to(cur_dir))
            break
        if cur_dir == cur_dir.parent:
            break
        cur_dir = cur_dir.parent
    if root is None or not base_sha:
        raise ValueError("no git root / base commit to confirm against")
    proc = subprocess.run(
        ["git", "-C", root, "show", f"{base_sha}:{rel}"],
        capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise ValueError(f"git show failed: {proc.stderr.strip()[:160]}")
    tmp = tempfile.NamedTemporaryFile(
        "w", suffix=".py", delete=False, encoding="utf-8")
    try:
        tmp.write(proc.stdout)
        tmp.close()
        old_mod = _load(tmp.name, module_name="_confirm_base_mod")
    finally:
        tmp.close()
        os.unlink(tmp.name)
    cur_mod = _load(fname, module_name="_confirm_cur_mod")
    old_f = getattr(old_mod, func_name)
    cur_f = getattr(cur_mod, func_name)
    _build = _bigrun_mod._build_adapter
    old_cands = _build(old_f)
    cur_cands = _build(cur_f)
    probe = [0, 1, 2, 3, 4]
    picked = None
    for idx in range(min(len(old_cands), len(cur_cands))):
        try:
            old_cands[idx][0](probe)
            cur_cands[idx][0](probe)
            picked = idx
            break
        except Exception:
            continue
    if picked is None:
        raise ValueError("no adapter shape runs on both versions")
    old_ad, cur_ad = old_cands[picked][0], cur_cands[picked][0]
    data = list(range(1000))

    def _timeit(adapter, reps):
        t0 = _now()
        for _ in range(reps):
            adapter(data)
        return (_now() - t0) / reps

    reps = 1
    while _timeit(cur_ad, reps) < 0.02 and reps < 1000:
        reps *= 10
    old_samples, cur_samples = [], []
    for rnd in range(7):
        if rnd % 2:
            cur_samples.append(_timeit(cur_ad, reps))
            old_samples.append(_timeit(old_ad, reps))
        else:
            old_samples.append(_timeit(old_ad, reps))
            cur_samples.append(_timeit(cur_ad, reps))

    def _median(values):
        ordered = sorted(values)
        return ordered[len(ordered) // 2]

    med_old, med_cur = _median(old_samples), _median(cur_samples)
    confirmed = _decide(before=med_cur, after=med_old,
                         min_improvement=margin)
    detail = (f"ABAB n=1000 reps={reps}: old {med_old * 1e6:.0f}us vs "
              f"new {med_cur * 1e6:.0f}us median (7 rounds)")
    return confirmed, detail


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
    parser.add_argument("--confirm-rank", action="store_true",
                        help="ABAB re-measure each rank-worsening failure "
                        "(base commit from the baseline preamble vs current "
                        "file, scaled n=1000); a worsening the re-measure "
                        "does not confirm (>margin) downgrades to advisory. "
                        "Best-effort: confirmation failures keep the FAIL.")
    args = parser.parse_args(argv)

    base_meta = read_preamble(args.baseline)
    mismatches = scope_mismatches(base_meta,
                                  read_preamble(args.current))
    if mismatches:
        print("Error: scan-scope mismatch -- baselines measured under "
              "different scopes are not comparable (" +
              "; ".join(mismatches) + "). Re-measure both sides with the "
              "same --target-type/--max-targets.", file=sys.stderr)
        sys.exit(2)
    base_rows = read_rows(args.baseline)
    cur_rows = read_rows(args.current)
    result = compare(base_rows, cur_rows, margin=args.margin)
    if args.confirm_rank and _confirmation_mod is not None:
        _confirm = _confirm_one
        _keys_of = _rank_failure_keys
        _lines_for = _rank_lines_for
        _drop = _drop_lines
        _stderr = sys.stderr
        for key in _keys_of(base_rows, cur_rows):
            label = f"{key[0]} :: {key[1]}"
            rank_lines = _lines_for(result["failures"], label)
            if not rank_lines:
                continue
            try:
                confirmed, detail = _confirm(
                    key, str(base_meta.get("commit") or ""), args.margin)
            except Exception as exc:
                print(f"confirm-rank: {label}: confirmation unavailable "
                      f"({type(exc).__name__}: {exc}); keeping FAIL",
                      file=_stderr)
                continue
            if not confirmed:
                _drop(result["failures"], rank_lines)
                result["advisories"].append(
                    f"{label} rank worsening NOT confirmed by ABAB "
                    f"re-measure ({detail}); downgraded to advisory")
    elif args.confirm_rank:
        print("confirm-rank: confirmation module unavailable; "
              "rank failures stand", file=sys.stderr)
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
