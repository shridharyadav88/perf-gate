"""Tests for UX-R01 council upgrades (safe 5): absolute keep floor (P2),
representative bench oracle (P1), output-equivalence oracle (P7), and
measured-coverage tally (P5)."""

from __future__ import annotations

import importlib.resources
import importlib.util
import sys


def _load_module(name: str, rel_path: str):
    pkg_skills = importlib.resources.files("perf_gate") / "skills"
    script_path = pkg_skills / rel_path
    spec = importlib.util.spec_from_file_location(name, str(script_path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


conf = _load_module("_test_ux_conf", "perf-gate/scripts/confirmation.py")
mech = _load_module("_test_ux_mech", "perf-gate/scripts/apply_and_verify.py")
base = _load_module("_test_ux_base", "perf-gate/scripts/generate_baseline_csv.py")

HOISTABLE = (
    "import re\n"
    "\n"
    "def clean(text):\n"
    '    pat = re.compile(r"\\s+")\n'
    '    return pat.sub(" ", text)\n'
)


class TestAbsoluteFloor:
    def test_below_floor_rejects_despite_relative_win(self):
        # 20% relative win, only 2us absolute: floor of 50us must reject.
        assert conf.decide_keep(10.0, 8.0, min_absolute_us=50.0) is False

    def test_above_floor_keeps(self):
        assert conf.decide_keep(1000.0, 800.0, min_absolute_us=50.0) is True

    def test_zero_floor_preserves_relative_only_behavior(self):
        assert conf.decide_keep(1000.0, 800.0, min_absolute_us=0.0) is True
        assert conf.decide_keep(1000.0, 980.0, min_absolute_us=0.0) is False

    def test_exactly_at_floor_rejects(self):
        assert conf.decide_keep(100.0, 90.0, min_absolute_us=10.0) is False


class TestCoverageSummary:
    def _rows(self):
        return [
            {"big_o_error": "", "line_profile_error": ""},
            {"big_o_error": "synthetic call failed for 'f' (scale 'x' as str: blah)",
             "line_profile_error": ""},
            {"big_o_error": "f() missing 1 required positional argument: 'm'",
             "line_profile_error": "f() missing 1 required positional argument: 'm'"},
            {"big_o_error": "main() takes 0 positional arguments but 1 was given",
             "line_profile_error": "main() takes 0 positional arguments but 1 was given"},
        ]

    def test_counts(self):
        s = base.coverage_summary(self._rows())
        assert s["targets"] == 4
        assert s["measured"] == 2
        assert s["unmeasured"] == 2
        assert s["big_o_only_failed"] == 1
        assert s["both_lanes_failed"] == 2
        assert s["line_only_failed"] == 0

    def test_reason_buckets(self):
        s = base.coverage_summary(self._rows())
        reasons = {e["reason"]: e["count"] for e in s["top_failure_reasons"]}
        assert reasons.get("synthetic-input synthesis failed") == 1
        assert reasons.get("multi-arg, no defaults (needs harness)") == 2
        assert reasons.get(
            "entry-point shape (module main fired under the profiler)") == 2

    def test_format_lines(self):
        lines = base.format_coverage(base.coverage_summary(self._rows()))
        assert lines[0].startswith("# coverage: 4 targets, 2 measured, 2 unmeasured")


class TestBenchAndEquivGates:
    def _write(self, tmp_path):
        mod = tmp_path / "target.py"
        mod.write_text(HOISTABLE)
        return mod

    def test_absolute_floor_reverts_identically(self, tmp_path, capsys):
        mod = self._write(tmp_path)
        before = mod.read_bytes()
        mech.main(["--file", str(mod), "--func", "clean",
                   "--min-absolute-us", "1000000000"])
        out = capsys.readouterr().out
        assert "REVERTED" in out
        assert mod.read_bytes() == before

    def test_constant_bench_reverts(self, tmp_path, capsys):
        # A bench independent of the rewrite cannot clear a predeclared
        # absolute floor: must revert deterministically (spawn-time jitter
        # alone once faked a relative-only win -- the exact noise P2 kills).
        mod = self._write(tmp_path)
        before = mod.read_bytes()
        bench = f"{sys.executable} -c \"pass\""
        mech.main(["--file", str(mod), "--func", "clean",
                   "--bench-cmd", bench, "--min-absolute-us", "1000000000"])
        out = capsys.readouterr().out
        assert "REVERTED" in out
        assert "bench" in out
        assert mod.read_bytes() == before

    def test_equivalence_change_reverts(self, tmp_path, capsys):
        # equiv oracle cats the target file: any rewrite changes it.
        mod = self._write(tmp_path)
        before = mod.read_bytes()
        equiv = f"{sys.executable} -c \"print(open(r'{mod}').read())\""
        mech.main(["--file", str(mod), "--func", "clean",
                   "--equiv-cmd", equiv])
        out = capsys.readouterr().out
        assert "REVERTED" in out
        assert "equivalence oracle" in out
        assert mod.read_bytes() == before

    def test_stable_equivalence_passes_through(self, tmp_path, capsys):
        mod = self._write(tmp_path)
        before = mod.read_bytes()
        equiv = f"{sys.executable} -c \"print('stable')\""
        mech.main(["--file", str(mod), "--func", "clean",
                   "--equiv-cmd", equiv])
        out = capsys.readouterr().out
        assert "KEPT" in out or "REVERTED" in out
        assert "equivalence oracle output changed" not in out
        if "REVERTED" in out:
            assert mod.read_bytes() == before
