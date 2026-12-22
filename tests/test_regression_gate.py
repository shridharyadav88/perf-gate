"""Tests for regression_gate.py (classified-CSV regression gate)."""

from __future__ import annotations

import importlib.resources
import importlib.util
import sys

import pytest


def _load_module(name: str, rel_path: str):
    pkg_skills = importlib.resources.files("perf_gate") / "skills"
    script_path = pkg_skills / rel_path
    spec = importlib.util.spec_from_file_location(name, str(script_path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


gate_mod = _load_module("_test_gate", "perf-gate/scripts/regression_gate.py")

COLS = ["file", "function", "empirical_big_o", "complexity_rank",
        "total_hotspot_time_us", "tier", "tier_detail"]


def _row(**overrides):
    row = {"file": "a.py", "function": "f", "empirical_big_o": "Linear",
           "complexity_rank": "2", "total_hotspot_time_us": "100.0",
           "tier": "tier1_review", "tier_detail": ""}
    row.update(overrides)
    return row


def _write(tmp_path, name, rows, meta=None):
    import csv
    path = tmp_path / name
    with open(path, "w", newline="", encoding="utf-8") as f:
        f.write("# tool_version=0.1.0\n# schema_version=1\n")
        for k, v in (meta or {}).items():
            f.write(f"# {k}={v}\n")
        writer = csv.DictWriter(f, fieldnames=COLS)
        writer.writeheader()
        writer.writerows(rows)
    return str(path)


class TestCompare:
    def test_identical_passes(self):
        result = gate_mod.compare([_row()], [_row()])
        assert result == {"failures": [], "advisories": [],
                          "improvements": [], "unknowns": []}

    def test_rank_increase_fails(self):
        result = gate_mod.compare([_row()], [_row(complexity_rank="5")])
        assert len(result["failures"]) == 1
        assert "2 -> 5" in result["failures"][0]

    def test_subms_rank_flap_is_advisory_not_failure(self):
        # 2026-12-21 trend incident: unchanged file flapped
        # Constant -> Linear on sub-ms fits; that is fit noise, not a
        # regression. Both fits at n=1000 are < 1ms (520us, ~107us).
        base = _row(complexity_rank="0",
                    empirical_big_o="Constant: time = 0.00052 (sec)")
        cur = _row(complexity_rank="2",
                   empirical_big_o="Linear: time = -2.3E-05 + 1.3E-07*n (sec)")
        result = gate_mod.compare([base], [cur])
        assert result["failures"] == []
        assert any("suspected flap" in a for a in result["advisories"])

    def test_large_fit_rank_worsening_still_fails(self):
        base = _row(complexity_rank="2",
                    empirical_big_o="Linear: time = 0.0001 + 1.0E-07*n (sec)")
        cur = _row(complexity_rank="5",
                   empirical_big_o="Quadratic: time = 0.001 + 2.0E-07*n^2 (sec)")
        result = gate_mod.compare([base], [cur])
        assert len(result["failures"]) == 1
        assert "2 -> 5" in result["failures"][0]

    def test_uniform_drift_buckets_into_summary(self):
        # 2026-12-21 trend shape: 49 advisories all upward. At >=20
        # rows the comparator collapses them to one SUSPECT-DRIFT line
        # and preserves the rows under drift_advisories.
        base = [_row(function=f"f{i}", total_hotspot_time_us="100.0")
                for i in range(25)]
        cur = [_row(function=f"f{i}", total_hotspot_time_us="120.0")
               for i in range(25)]
        result = gate_mod.compare(base, cur)
        assert result["failures"] == []
        assert len(result["advisories"]) == 1
        assert result["advisories"][0].startswith("SUSPECT-DRIFT: 25")
        assert "median +20%" in result["advisories"][0]
        assert len(result["drift_advisories"]) == 25
        assert result["suspect_drift"] == result["advisories"][0]

    def test_small_drift_stays_per_row(self):
        base = [_row(function=f"f{i}", total_hotspot_time_us="100.0")
                for i in range(19)]
        cur = [_row(function=f"f{i}", total_hotspot_time_us="120.0")
               for i in range(19)]
        result = gate_mod.compare(base, cur)
        assert len(result["advisories"]) == 19
        assert "suspect_drift" not in result
        assert "drift_advisories" not in result

    def test_rank_worse_but_fit_not_worse_is_advisory(self):
        # install_skills shape from the Dec-22 re-seed compare: rank
        # 2 -> 3 but the new fit is faster at n=1000 (56ms -> 37ms).
        base = _row(complexity_rank="2", empirical_big_o=
                    "Linear: time = 0.0033 + 5.3E-05*n (sec)")
        cur = _row(complexity_rank="3", empirical_big_o=
                   "Linearithmic: time = -0.00034 + 5.4E-06*n*log(n) (sec)")
        result = gate_mod.compare([base], [cur])
        assert result["failures"] == []
        assert any("did not worsen" in a for a in result["advisories"])

    def test_fit_time_parser_shapes(self):
        f = gate_mod._fit_time_us_at
        assert f("Constant: time = 0.00052 (sec)") == pytest.approx(520.0)
        assert f("Linear: time = -2.3E-05 + 1.3E-07*n (sec)") == \
            pytest.approx(107.0)
        assert f("Linearithmic: time = -0.00039 + 1.8E-06*n*log(n) (sec)") == \
            pytest.approx((-0.00039 + 1.8e-06 * 1000 * 6.907755) * 1e6,
                          rel=1e-3)
        assert f("Logarithmic: time = -0.0015 + 0.00072*log(n) (sec)") == \
            pytest.approx((-0.0015 + 0.00072 * 6.907755) * 1e6, rel=1e-3)
        assert f("Linear") is None
        assert f("") is None

    def test_rank_decrease_is_improvement(self):
        result = gate_mod.compare([_row(complexity_rank="5")], [_row()])
        assert result["failures"] == []
        assert len(result["improvements"]) == 1

    def test_unknown_baseline_never_fails(self):
        result = gate_mod.compare([_row(complexity_rank="-1")],
                                  [_row(complexity_rank="5")])
        assert result["failures"] == []

    def test_new_actionable_row_fails(self):
        rows = [_row(), _row(function="g", tier="tier1_review")]
        new = [_row(), _row(function="g", tier="tier0_str_join")]
        result = gate_mod.compare(rows, new)
        assert any("newly tier0_str_join" in f or
                   "entered tier0_str_join" in f for f in result["failures"])

    def test_missing_current_row_is_unknown_not_improvement(self):
        # Step-0 fix (UX-R02): a baseline row absent from current must
        # never read as resolved/improved -- deletion, a scope/cap change,
        # and a truncated scan are indistinguishable in the CSVs.
        result = gate_mod.compare([_row(), _row(function="g")], [_row()])
        assert result["improvements"] == []
        assert result["failures"] == []
        assert len(result["unknowns"]) == 1
        assert "a.py :: g missing from current run" in result["unknowns"][0]

    def test_unmeasured_current_row_is_unknown(self):
        bad = _row(complexity_rank="-1",
                   big_o_error="synthetic call failed",
                   line_profile_error="missing arg")
        result = gate_mod.compare([_row()], [bad])
        assert result["failures"] == []
        assert result["improvements"] == []
        assert len(result["unknowns"]) == 1
        assert "unmeasured in current run" in result["unknowns"][0]

    def test_unmeasured_baseline_row_is_unknown(self):
        bad = _row(complexity_rank="-1",
                   big_o_error="synthetic call failed",
                   line_profile_error="missing arg")
        result = gate_mod.compare([bad], [_row(complexity_rank="6")])
        assert result["failures"] == []
        assert len(result["unknowns"]) == 1
        assert "unmeasured in baseline run" in result["unknowns"][0]

    def test_unranked_current_row_is_unknown(self):
        result = gate_mod.compare([_row()], [_row(complexity_rank="")])
        assert result["failures"] == []
        assert len(result["unknowns"]) == 1
        assert "rank unmeasured in current run" in result["unknowns"][0]

    def test_time_drift_is_advisory_by_default(self):
        result = gate_mod.compare(
            [_row()], [_row(total_hotspot_time_us="150.0")], margin=0.10)
        assert result["failures"] == []
        assert len(result["advisories"]) == 1
        assert "+50%" in result["advisories"][0]

    def test_small_drift_ignored(self):
        result = gate_mod.compare(
            [_row()], [_row(total_hotspot_time_us="105.0")], margin=0.10)
        assert result["advisories"] == []


class TestCli:
    def test_exit_codes(self, tmp_path, capsys):
        base = _write(tmp_path, "base.csv", [_row()])
        same = _write(tmp_path, "same.csv", [_row()])
        gate_mod.main(["--baseline", base, "--current", same])
        assert "No blocking regressions." in capsys.readouterr().out
        worse = _write(tmp_path, "worse.csv", [_row(complexity_rank="6")])
        with pytest.raises(SystemExit) as exc:
            gate_mod.main(["--baseline", base, "--current", worse])
        assert exc.value.code == 1

    def test_strict_time_promotes_advisory(self, tmp_path, capsys):
        base = _write(tmp_path, "base.csv", [_row()])
        slow = _write(tmp_path, "slow.csv",
                       [_row(total_hotspot_time_us="300.0")])
        gate_mod.main(["--baseline", base, "--current", slow])
        assert "ADVISORY" in capsys.readouterr().out
        with pytest.raises(SystemExit) as exc:
            gate_mod.main(["--baseline", base, "--current", slow,
                           "--strict-time"])
        assert exc.value.code == 1
        assert "FAIL" in capsys.readouterr().out

    def test_missing_row_prints_unknown_and_passes(self, tmp_path, capsys):
        base = _write(tmp_path, "base.csv", [_row(), _row(function="g")])
        cur = _write(tmp_path, "cur.csv", [_row()])
        gate_mod.main(["--baseline", base, "--current", cur])
        out = capsys.readouterr().out
        assert "UNKNOWN:" in out
        assert "missing from current run" in out
        assert "No blocking regressions." in out

    def test_scope_mismatch_exits_two(self, tmp_path, capsys):
        base = _write(tmp_path, "base.csv", [_row()],
                      meta={"target_type": "repo", "max_targets": "30"})
        cur = _write(tmp_path, "cur.csv", [_row()],
                     meta={"target_type": "repo", "max_targets": "0"})
        with pytest.raises(SystemExit) as exc:
            gate_mod.main(["--baseline", base, "--current", cur])
        assert exc.value.code == 2
        assert "scope mismatch" in capsys.readouterr().err

    def test_matching_scope_passes(self, tmp_path, capsys):
        meta = {"target_type": "repo", "max_targets": "0"}
        base = _write(tmp_path, "base.csv", [_row()], meta=meta)
        cur = _write(tmp_path, "cur.csv", [_row()], meta=meta)
        gate_mod.main(["--baseline", base, "--current", cur])
        assert "No blocking regressions." in capsys.readouterr().out

    def test_scope_mismatches_pure(self):
        assert gate_mod.scope_mismatches(
            {"target_type": "repo", "max_targets": "30"},
            {"target_type": "repo", "max_targets": "0"}) == \
            ["max_targets: '30' vs '0'"]
        # Absent on one side = unknown scope, not a refusal (backcompat
        # with artifacts stamped before scope metadata existed).
        assert gate_mod.scope_mismatches({"target_type": "repo"}, {}) == []

    def test_missing_tier_column_exits_two(self, tmp_path):
        bad = tmp_path / "bad.csv"
        bad.write_text("file,function\n")
        with pytest.raises(SystemExit) as exc:
            gate_mod.main(["--baseline", str(bad),
                           "--current", str(bad)])
        assert exc.value.code == 2

    def test_missing_file_exits_two(self, tmp_path):
        with pytest.raises(SystemExit) as exc:
            gate_mod.main(["--baseline", str(tmp_path / "no.csv"),
                           "--current", str(tmp_path / "no.csv")])
        assert exc.value.code == 2


class TestConfirmRank:
    """--confirm-rank: ABAB re-measure downgrades unconfirmed rank FAILs.

    Fabricated CSVs claim a rank worsening with large-fit evidence (so
    compare() FAILs); the tmp git repo decides the truth -- identical
    code must downgrade, a genuine O(n^2) rewrite must stay FAIL.
    """

    V1 = ("def total(xs):\n"
          "    t = 0\n"
          "    for x in xs:\n"
          "        t += x\n"
          "    return t\n")
    V2_SAME = V1 + "# comment-only change\n"
    V2_QUAD = ("def total(xs):\n"
               "    t = 0\n"
               "    for x in xs:\n"
               "        for y in xs:\n"
               "            if y == x:\n"
               "                t += 1\n"
               "    return t\n")

    def _repo(self, tmp_path, v1, v2):
        import subprocess

        repo = tmp_path / "repo"
        repo.mkdir()
        mod = repo / "mod.py"

        def _git(*a):
            return subprocess.run(["git", "-C", str(repo), *a],
                                  capture_output=True, text=True,
                                  check=True).stdout.strip()

        _git("init", "-q")
        _git("config", "user.email", "t@t.t")
        _git("config", "user.name", "t")
        mod.write_text(v1)
        _git("add", "mod.py")
        _git("commit", "-qm", "v1")
        sha1 = _git("rev-parse", "HEAD")
        mod.write_text(v2)
        _git("add", "mod.py")
        _git("commit", "-qm", "v2")
        sha2 = _git("rev-parse", "HEAD")
        return mod, sha1, sha2

    def _run(self, tmp_path, capsys, v2):
        mod, sha1, sha2 = self._repo(tmp_path, self.V1, v2)
        base = _write(tmp_path, "base.csv", [_row(
            file=str(mod), function="total", complexity_rank="2",
            empirical_big_o="Linear: time = 0.001 + 1.0E-06*n (sec)")],
            meta={"commit": sha1})
        cur = _write(tmp_path, "cur.csv", [_row(
            file=str(mod), function="total", complexity_rank="5",
            empirical_big_o="Quadratic: time = 0.001 + 2.0E-07*n^2 (sec)")],
            meta={"commit": sha2})
        code = 0
        try:
            gate_mod.main(["--baseline", base, "--current", cur,
                           "--confirm-rank"])
        except SystemExit as exc:
            code = exc.code or 0
        return code, capsys.readouterr().out

    def test_identical_code_downgrades(self, tmp_path, capsys):
        code, out = self._run(tmp_path, capsys, self.V2_SAME)
        assert code == 0
        assert "NOT confirmed by ABAB" in out

    def test_genuine_worsening_stays_failure(self, tmp_path, capsys):
        code, out = self._run(tmp_path, capsys, self.V2_QUAD)
        assert code == 1
        assert "complexity rank 2 -> 5" in out
