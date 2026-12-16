"""N4 seeded-regression benchmark: does pr_gate catch planted slowdowns?

Each seed rewrites one function in place (same path, so row keys match),
profiles both sides through the real pipeline (generate_baseline_csv
build_rows -> classify_findings -> pr_gate.verdict), and asserts the
expected gate outcome. This measures recall -- the evidence any
"prevents regressions" claim stands on. A seed that stops being caught
fails here loudly instead of silently degrading the gate.

Seeds:
* RANK   -- linear sum -> O(n^2) nested count: must FAIL (rank worsening).
* TIER0  -- join-comprehension -> manual str accumulation: must FAIL
            (newly tier0_str_join, static/deterministic).
* DRIFT  -- same loop, ~6x dummy arithmetic inside: must ADVISE
            (hotspot drift beyond margin), never fail, never pass silent.
* CONTROL-- identical code both sides: must not fail (false-positive
            guard; advisories tolerated, failures are not).
"""

from __future__ import annotations

import importlib.resources
import importlib.util
import sys
import types


def _load_module(name: str, rel_path: str):
    pkg_skills = importlib.resources.files("perf_gate") / "skills"
    script_path = pkg_skills / rel_path
    spec = importlib.util.spec_from_file_location(name, str(script_path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


gen = _load_module("_test_seed_gen", "perf-gate/scripts/generate_baseline_csv.py")
clf = _load_module("_test_seed_clf", "perf-gate/scripts/classify_findings.py")
prgate = _load_module("_test_seed_prg", "perf-gate/scripts/pr_gate.py")


def _args():
    return types.SimpleNamespace(
        min_n=20, max_n=400, n_measures=5, n_timings=3, n_repeats=1,
        timeout=60, llm_harness=False, llm_budget=0)


def _profile(path, func, args=None):
    """Profile *func* at *path* as it currently reads; return classified row."""
    rows = gen.build_rows([(str(path), func)], args or _args())
    clf.classify_rows(rows)
    assert len(rows) == 1
    return rows[0]


def _csv_roundtrip(row, csv_path):
    """Serialize one row through the real CSV schema and read it back.

    build_rows yields int ranks/float times; the verdict parser expects
    CSV strings. Round-tripping keeps the benchmark faithful to the
    production path (and would have hidden a real parse regression).
    """
    import csv as _csv
    fieldnames = list(gen.FIELDNAMES) + [
        c for c in clf.OUTPUT_FIELDNAMES_SUFFIX if c not in gen.FIELDNAMES]
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = _csv.DictWriter(f, fieldnames=fieldnames,
                                 extrasaction="ignore")
        writer.writeheader()
        writer.writerow(row)
    back = prgate.read_classified(str(csv_path))
    assert len(back) == 1
    return back[0]


def _run_seed(tmp_path, func, v1: str, v2: str, args=None):
    target = tmp_path / "mod.py"
    target.write_text(v1)
    base_row = _csv_roundtrip(_profile(target, func, args), tmp_path / "base.csv")
    target.write_text(v2)
    cur_row = _csv_roundtrip(_profile(target, func, args), tmp_path / "cur.csv")
    return prgate.verdict([(str(target), func)], [base_row], [cur_row]), base_row, cur_row


# Python-level loops on BOTH sides: a builtin-sum baseline fits Constant
# at small n on fast machines (timer noise swamps the slope), which made
# this seed flake in CI. Manual loops scale measurably at n=100..2000.
RANK_V1 = ("def total(xs):\n"
           "    t = 0\n"
           "    for x in xs:\n"
           "        t += x\n"
           "    return t\n")
RANK_V2 = ("def total(xs):\n"
           "    t = 0\n"
           "    for x in xs:\n"
           "        for y in xs:\n"
           "            if y == x:\n"
           "                t += 1\n"
           "    return t\n")

TIER0_V1 = "def join(xs):\n    return ''.join(str(x) for x in xs)\n"
TIER0_V2 = ("def join(xs):\n"
            "    s = ''\n"
            "    for x in xs:\n"
            "        s += str(x)\n"
            "    return s\n")

DRIFT_V1 = ("def total(xs):\n"
            "    t = 0\n"
            "    for x in xs:\n"
            "        t += x * 2\n"
            "    return t\n")
DRIFT_V2 = ("def total(xs):\n"
            "    t = 0\n"
            "    for x in xs:\n"
            "        acc = 0\n"
            "        for _ in range(6):\n"
            "            acc += x\n"
            "        t += acc * 2\n"
            "    return t\n")


class TestSeededBenchmark:
    def test_rank_worsening_seed_fails(self, tmp_path):
        args = types.SimpleNamespace(
            min_n=100, max_n=2000, n_measures=6, n_timings=3, n_repeats=1,
            timeout=120, llm_harness=False, llm_budget=0)
        result, base_row, cur_row = _run_seed(
            tmp_path, "total", RANK_V1, RANK_V2, args=args)
        assert result["failures"], (
            f"rank seed not caught: base rank={base_row.get('complexity_rank')} "
            f"({base_row.get('big_o_error') or base_row.get('empirical_big_o')}) "
            f"-> cur rank={cur_row.get('complexity_rank')} "
            f"({cur_row.get('big_o_error') or cur_row.get('empirical_big_o')}); "
            f"tiers {base_row.get('tier')} -> {cur_row.get('tier')}")

    def test_tier0_seed_fails(self, tmp_path):
        result, base_row, cur_row = _run_seed(tmp_path, "join", TIER0_V1, TIER0_V2)
        assert any("tier0_str_join" in f for f in result["failures"]), (
            f"tier0 seed not caught: {result}; tiers "
            f"{base_row.get('tier')} -> {cur_row.get('tier')} "
            f"({cur_row.get('tier_detail')})")

    def test_drift_seed_advises_not_fails(self, tmp_path):
        result, base_row, cur_row = _run_seed(tmp_path, "total", DRIFT_V1, DRIFT_V2)
        assert result["failures"] == [], result
        assert any("hotspot" in a for a in result["advisories"]), (
            f"drift seed not advised: base_hot={base_row.get('total_hotspot_time_us')} "
            f"cur_hot={cur_row.get('total_hotspot_time_us')} "
            f"errors=({base_row.get('big_o_error')!r}, {cur_row.get('big_o_error')!r}, "
            f"{base_row.get('line_profile_error')!r}, {cur_row.get('line_profile_error')!r})")

    def test_control_identical_code_never_fails(self, tmp_path):
        result, _, _ = _run_seed(tmp_path, "total", DRIFT_V1, DRIFT_V1)
        assert result["failures"] == [], result
