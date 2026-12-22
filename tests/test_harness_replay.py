"""Tests for saved-harness replay (harness_store + generate_baseline lane).

Fixture repo layout mirrors a real target: source module +
``.perf-gate/harnesses/manifest.json`` + flat hashed builder files.
Generation itself is covered in test_generate_harnesses_rc.py.
"""

from __future__ import annotations

import hashlib
import importlib.resources
import importlib.util
import json
import sys
import tempfile
import textwrap
import types
from pathlib import Path

import pytest


def _load_module(name: str, rel_path: str):
    pkg_skills = importlib.resources.files("perf_gate") / "skills"
    script_path = pkg_skills / rel_path
    spec = importlib.util.spec_from_file_location(name, str(script_path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


store = _load_module("_test_harness_store", "perf-gate/scripts/harness_store.py")
gen = _load_module("_test_gen_harness", "perf-gate/scripts/generate_baseline_csv.py")

MOD_SRC = textwrap.dedent('''\
    import ast
    import enum
    from dataclasses import dataclass


    @dataclass
    class Plan:
        safe: list
        name: str = "p"


    class Mode(enum.Enum):
        A = 1
        B = 2


    def total_plan(plan):
        return sum(plan.safe)


    def count_lines(path):
        with open(path) as fh:
            return sum(1 for _ in fh)


    def total_items(items):
        return sum(items)


    def ast_nodes(node: ast.AST):
        return len(list(ast.walk(node)))


    def pick(mode: Mode, items):
        return sum(items) + mode.value


    def sum_fixed(items, pad):
        return sum(items)
    ''')


def _args(**over):
    ns = types.SimpleNamespace(
        min_n=10, max_n=400, n_measures=4, n_timings=2, n_repeats=1,
        timeout=60, trust_harnesses=True, no_harnesses=False,
        harness_dir=None, llm_harness=False)
    for k, v in over.items():
        setattr(ns, k, v)
    return ns


def _write_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".perf-gate" / "harnesses" / "builders").mkdir(parents=True)
    mod = repo / "mod.py"
    mod.write_text(MOD_SRC)
    return repo


def _add_entry(repo: Path, func: str, kind: str, payload: bytes,
               suffix: str, **extra):
    mod = repo / "mod.py"
    rel_builder = f"builders/{store.builder_filename('mod.py', func, suffix)}"
    (repo / ".perf-gate" / "harnesses" / rel_builder).write_bytes(payload)
    key = store.entry_key(repo, str(mod), func)
    manifest_path = repo / ".perf-gate" / "harnesses" / "manifest.json"
    doc = {"schema_version": 1, "entries": {}}
    if manifest_path.exists():
        doc = json.loads(manifest_path.read_text())
    entry = {
        "kind": kind,
        "builder": rel_builder,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "signature_sha256": store.signature_fingerprint(str(mod), func),
        "provenance": "mined",
    }
    entry.update(extra)
    doc["entries"][key] = entry
    manifest_path.write_text(json.dumps(doc, indent=1))
    return entry


def _profile(repo: Path, func: str, **arg_over):
    records: list = []
    row = gen._profile_big_o_field(
        str(repo / "mod.py"), func, {}, _args(**arg_over), records)
    rec = records[-1] if records else {}
    return row, rec


TIERA_ITEMS = (
    "def build_input(n):\n"
    "    return (([1] * n,), {})\n"
).encode()


class TestTierAReplay:
    def test_plain_builder_measures_with_harness_provenance(self, tmp_path):
        repo = _write_repo(tmp_path)
        _add_entry(repo, "total_items", "tierA", TIERA_ITEMS, ".py")
        row, rec = _profile(repo, "total_items")
        assert row["big_o_error"] == ""
        assert rec["provenance"] == "harness"
        assert rec["harness_manifest_sha"]

    def test_untrusted_refuses_and_falls_back(self, tmp_path):
        repo = _write_repo(tmp_path)
        _add_entry(repo, "total_items", "tierA", TIERA_ITEMS, ".py")
        row, rec = _profile(repo, "total_items", trust_harnesses=False)
        assert rec["harness_refused"] == "untrusted-harness"
        assert row["big_o_error"] == ""  # probe lane still measures it
        assert rec["provenance"] == "synthetic"

    def test_tampered_builder_refused(self, tmp_path):
        repo = _write_repo(tmp_path)
        entry = _add_entry(repo, "total_items", "tierA", TIERA_ITEMS, ".py")
        bpath = repo / ".perf-gate" / "harnesses" / entry["builder"]
        bpath.write_bytes(bpath.read_bytes() + b"# tamper\n")
        row, rec = _profile(repo, "total_items")
        assert rec["harness_refused"] == "hash-mismatch"
        assert row["big_o_error"] == ""

    def test_disabled_entry_refused(self, tmp_path):
        repo = _write_repo(tmp_path)
        _add_entry(repo, "total_items", "tierA", TIERA_ITEMS, ".py",
                   disabled=True)
        row, rec = _profile(repo, "total_items")
        assert rec["harness_refused"] == "disabled"

    def test_no_harnesses_flag_skips_replay(self, tmp_path):
        repo = _write_repo(tmp_path)
        _add_entry(repo, "total_items", "tierA", TIERA_ITEMS, ".py")
        row, rec = _profile(repo, "total_items", no_harnesses=True)
        assert rec["provenance"] == "synthetic"
        assert rec["harness_refused"] is None


def _tierb_spec(func: str):
    specs = {
        "total_plan": {"args": [{"type": "object", "class": "Plan",
                                 "fields": {"safe": {"type": "plain",
                                                     "value": [1],
                                                     "scale": True}}}],
                       "kwargs": {}},
        "count_lines": {"args": [{"type": "path", "suffix": ".txt",
                                  "lines": "scale", "text": "hello"}],
                        "kwargs": {}},
        "ast_nodes": {"args": [{"type": "ast", "ast_class": "FunctionDef",
                                "body_count": "scale"}],
                      "kwargs": {}},
        "pick": {"args": [{"type": "object", "class": "Mode"},
                          {"type": "plain", "value": [1], "scale": True}],
                 "kwargs": {}},
    }
    return json.dumps(specs[func]).encode()


class TestTierBReplay:
    @pytest.mark.parametrize("func", ["total_plan", "count_lines",
                                      "ast_nodes", "pick"])
    def test_approved_spec_measures(self, tmp_path, func):
        repo = _write_repo(tmp_path)
        _add_entry(repo, func, "tierB", _tierb_spec(func), ".json",
                   approved=True)
        row, rec = _profile(repo, func)
        assert row["big_o_error"] == "", (func, rec)
        assert rec["provenance"] == "harness"

    def test_unapproved_spec_refused(self, tmp_path):
        repo = _write_repo(tmp_path)
        _add_entry(repo, "total_plan", "tierB", _tierb_spec("total_plan"),
                   ".json", approved=False)
        row, rec = _profile(repo, "total_plan")
        assert rec["harness_refused"] == "unapproved-tierB"
        assert row["big_o_error"] != ""  # probe cannot invent a Plan

    def test_path_temp_dirs_cleaned_up(self, tmp_path):
        repo = _write_repo(tmp_path)
        _add_entry(repo, "count_lines", "tierB",
                   _tierb_spec("count_lines"), ".json", approved=True)
        before = set(Path(tempfile.gettempdir()).glob("harness-*"))
        row, _rec = _profile(repo, "count_lines")
        assert row["big_o_error"] == ""
        after = set(Path(tempfile.gettempdir()).glob("harness-*"))
        assert after <= before


class TestHonestConstant:
    def test_unused_growth_builder_measures_constant(self, tmp_path):
        repo = _write_repo(tmp_path)
        builder = (
            "def build_input(n):\n"
            "    return (([1, 2, 3], [0] * n), {})\n"
        ).encode()
        _add_entry(repo, "sum_fixed", "tierA", builder, ".py")
        row, rec = _profile(repo, "sum_fixed")
        assert row["big_o_error"] == ""
        assert rec["provenance"] == "harness"
        assert row["empirical_big_o"].startswith("Constant")


class TestNoHarnessRegression:
    def test_probe_lane_unchanged_without_dir(self, tmp_path):
        repo = _write_repo(tmp_path)  # no manifest written
        row, rec = _profile(repo, "total_items")
        assert row["big_o_error"] == ""
        assert rec["provenance"] == "synthetic"
        assert rec["harness_refused"] is None
