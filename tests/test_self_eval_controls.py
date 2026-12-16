"""G3 self-eval controls (UX-R02 step 1): versioned +/- control set.

The manifest at tests/controls/cases.json is the versioned source of truth:
each case carries its expected outcome and the rationale for its label, so
a label is independently justified in writing -- never copied from whatever
the gate under test happens to do today. Deterministic assertions only;
no timing-dependent verdicts live here (calibrated timing replays belong
to the bench lane, not the control suite).

Replay triggers (see .github/workflows/self-eval.yml): every release, every
gate change, every profiler-dependency change. When the runner changes
(Python minor, kernel, CPU class, big-O/line-profiler pins), labels must be
re-confirmed on a representative workload and the manifest version bumped --
never silently edited to pass.
"""

from __future__ import annotations

import importlib.resources
import importlib.util
import json
import sys


def _load_module(name: str, rel_path: str):
    pkg_skills = importlib.resources.files("perf_gate") / "skills"
    script_path = pkg_skills / rel_path
    spec = importlib.util.spec_from_file_location(name, str(script_path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _load_by_path(name: str, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


conf = _load_module("_test_g3_conf", "perf-gate/scripts/confirmation.py")
gate = _load_module("_test_g3_gate", "perf-gate/scripts/regression_gate.py")
base = _load_module("_test_g3_base", "perf-gate/scripts/generate_baseline_csv.py")
mech = _load_module("_test_g3_mech", "perf-gate/scripts/apply_and_verify.py")

CONTROLS = importlib.resources.files("perf_gate") / ".." / ".." / "tests" / "controls"
# importlib.resources anchors at the installed package; when running from a
# source checkout the tests dir sits beside src/. Resolve robustly:
try:
    _manifest_bytes = (CONTROLS / "cases.json").read_bytes()
except (FileNotFoundError, NotADirectoryError, TypeError):
    import pathlib
    _manifest_bytes = (pathlib.Path(__file__).parent / "controls"
                       / "cases.json").read_bytes()
MANIFEST = json.loads(_manifest_bytes)
CASES = {c["id"]: c for c in MANIFEST["cases"]}

REQUIRED_CASES = {
    "NEG-NOISE-FLOOR", "NEG-BELOW-MARGIN", "NEG-FASTER-BUT-WRONG",
    "NEG-SEEDED-REGRESSION", "POS-REAL-KEEP", "UNMEASURED-NOT-A-PASS",
    "COV-TALLY", "BENCH-ABAB-INTERLEAVED",
}


def _fixture(name):
    import pathlib
    return _load_by_path(f"_test_g3_{name}",
                         pathlib.Path(__file__).parent / "controls"
                         / f"fixture_{name}.py")


def _row(**overrides):
    row = {"file": "a.py", "function": "f", "empirical_big_o": "Linear",
           "complexity_rank": "2", "total_hotspot_time_us": "100.0",
           "tier": "tier1_review", "tier_detail": "",
           "big_o_error": "", "line_profile_error": ""}
    row.update(overrides)
    return row


class TestManifest:
    def test_versioned_and_complete(self):
        assert isinstance(MANIFEST["version"], int) and MANIFEST["version"] >= 1
        ids = [c["id"] for c in MANIFEST["cases"]]
        assert len(ids) == len(set(ids)), "duplicate control ids"
        assert REQUIRED_CASES <= set(ids)

    def test_replay_triggers_declared(self):
        for trigger in ("release", "gate_change",
                        "profiler_dependency_change"):
            assert trigger in MANIFEST["replay_on"]

    def test_every_case_has_rationale_and_expectation(self):
        for case in MANIFEST["cases"]:
            assert case["rationale"].strip(), case["id"]
            assert case["expected"].strip(), case["id"]
            assert case["kind"].strip(), case["id"]

    def test_rebaseline_policy_declared(self):
        assert "re-baseline" in MANIFEST["rebaseline"]


class TestNegativeControls:
    def test_noise_floor_rejected(self):
        assert CASES["NEG-NOISE-FLOOR"]["expected"] == "reject"
        assert conf.decide_keep(10.0, 8.0, min_absolute_us=50.0) is False

    def test_below_margin_rejected(self):
        assert CASES["NEG-BELOW-MARGIN"]["expected"] == "reject"
        assert conf.decide_keep(1000.0, 980.0) is False

    def test_faster_but_wrong_caught_by_equivalence(self):
        assert CASES["NEG-FASTER-BUT-WRONG"]["expected"] == "reject"
        good = _fixture("good")
        broken = _fixture("broken")
        sample = "a  b\tc\n\n d"
        assert good.clean(sample) != broken.clean(sample)

    def test_seeded_regression_detected(self):
        assert CASES["NEG-SEEDED-REGRESSION"]["expected"] == "fail"
        result = gate.compare([_row()], [_row(complexity_rank="6")])
        assert len(result["failures"]) == 1
        assert result["unknowns"] == []


class TestPositiveControl:
    def test_real_keep_accepted(self):
        assert CASES["POS-REAL-KEEP"]["expected"] == "keep"
        assert conf.decide_keep(10000.0, 7000.0,
                                min_absolute_us=50.0) is True

    def test_equivalence_identical_outputs(self):
        good = _fixture("good")
        sample = "a  b\tc\n\n d"
        assert good.clean(sample) == good.clean(sample) == "a b c d"


class TestUnmeasuredIsNotAPass:
    def test_missing_row_is_unknown_not_pass(self):
        # Distinct-outcome assertion: an unmeasured/missing case must not
        # silently count as either a pass or a genuine rejection.
        assert CASES["UNMEASURED-NOT-A-PASS"]["expected"] == "unknown"
        result = gate.compare([_row(), _row(function="g")], [_row()])
        assert result["improvements"] == []
        assert result["failures"] == []
        assert len(result["unknowns"]) == 1

    def test_unmeasured_row_is_unknown_not_pass(self):
        bad = _row(complexity_rank="-1", big_o_error="x",
                   line_profile_error="y")
        result = gate.compare([_row()], [bad])
        assert result["improvements"] == []
        assert result["failures"] == []
        assert len(result["unknowns"]) == 1


class TestABABControl:
    def test_interleaved_states_and_stats(self, tmp_path):
        assert CASES["BENCH-ABAB-INTERLEAVED"]["expected"] == "interleaved"
        target = tmp_path / "mod.py"
        target.write_text("MARKER = 'old'\n")
        seen_states = []
        scripted = {"old": iter([100.0, 102.0, 98.0, 101.0, 99.0]),
                    "new": iter([70.0, 71.0, 69.0, 72.0, 70.0])}

        def fake_runner(cmd, timeout):
            content = target.read_text()
            state = "old" if "'old'" in content else "new"
            seen_states.append(state)
            return next(scripted[state])

        stats = mech._measure_bench_ab(
            "ignored", str(target), "MARKER = 'old'\n", "MARKER = 'new'\n",
            timeout=None, repeats=5, runner=fake_runner)
        assert seen_states == ["old", "new"] * 5
        assert stats["before_min_us"] == 98.0
        assert stats["after_min_us"] == 69.0
        assert 0 < stats["before_cv"] < 0.1
        assert 0 < stats["after_cv"] < 0.1
        lo, hi = stats["paired_delta_pct_ci95"]
        assert lo < stats["paired_delta_pct_mean"] < hi
        assert stats["paired_delta_pct_mean"] < -25.0
        # Leaves the file in the new state (caller handles keep/revert).
        assert target.read_text() == "MARKER = 'new'\n"


class TestCoverageControl:
    def test_tally_counts_and_reasons(self):
        assert CASES["COV-TALLY"]["expected"] == "tally"
        rows = [
            _row(),
            _row(function="g", complexity_rank="-1",
                 big_o_error="synthetic call failed for 'g'",
                 line_profile_error="missing arg"),
        ]
        summary = base.coverage_summary(rows)
        assert summary["targets"] == 2
        assert summary["measured"] == 1
        assert summary["unmeasured"] == 1
        assert summary["both_lanes_failed"] == 1
        reasons = {e["reason"] for e in summary["top_failure_reasons"]}
        assert "synthetic-input synthesis failed" in reasons
