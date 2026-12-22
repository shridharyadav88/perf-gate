"""Tests for generate_harnesses.py (mined-first conversion + LLM fallback).

Fixture repo has a caller module with real call sites, so mined
conversion runs fully offline; the LLM path is exercised with a
monkeypatched `llm_harness.generate_text`.
"""

from __future__ import annotations

import importlib.resources
import importlib.util
import json
import sys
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


gh = _load_module("_test_gen_harness_cli", "perf-gate/scripts/generate_harnesses.py")
store = _load_module("_test_harness_store2", "perf-gate/scripts/harness_store.py")
llm = _load_module("_test_llm_harness_gh", "perf-gate/scripts/llm_harness.py")
gen = _load_module("_test_gen_base_gh", "perf-gate/scripts/generate_baseline_csv.py")

MOD_SRC = textwrap.dedent('''\
    from dataclasses import dataclass


    @dataclass
    class Plan:
        safe: list
        name: str = "p"


    def total_plan(plan):
        return sum(plan.safe)


    def total_items(items):
        return sum(items)


    def count_lines(path):
        with open(path) as fh:
            return sum(1 for _ in fh)


    def run_cmd(cmd):
        return len(cmd)
    ''')

CALLER_SRC = textwrap.dedent('''\
    from mod import Plan, total_plan, total_items, count_lines


    def demo():
        total_plan(Plan(safe=[1, 2, 3]))
        total_items([4, 5])
        count_lines("/tmp/whatever.txt")
    ''')


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mod.py").write_text(MOD_SRC)
    (repo / "caller.py").write_text(CALLER_SRC)
    return repo


def _gen(repo: Path, func: str, **kw):
    mod = repo / "mod.py"
    harness_dir = repo / ".perf-gate" / "harnesses"
    budget = {"remaining": kw.pop("budget", 5)}
    rec = gh.generate_for_target(
        str(repo), str(mod), func, harness_dir, "ollama", None, 10.0,
        kw.pop("approve", False), budget, kw.pop("refusals", {}))
    return rec, harness_dir


def _manifest(harness_dir: Path):
    return json.loads((harness_dir / "manifest.json").read_text())


def _key(repo: Path, func: str) -> str:
    return store.entry_key(repo, str(repo / "mod.py"), func)


class TestMinedConversion:
    def test_object_template_becomes_tierB_spec(self, tmp_path):
        repo = _repo(tmp_path)
        rec, hdir = _gen(repo, "total_plan", approve=True)
        assert rec["status"] == "generated", rec
        assert rec["kind"] == "tierB" and rec["provenance"] == "mined"
        entry = _manifest(hdir)["entries"][_key(repo, "total_plan")]
        assert entry["approved"] is True
        spec = json.loads((hdir / entry["builder"]).read_text())
        assert spec["args"][0]["type"] == "object"
        assert spec["args"][0]["class"] == "Plan"

    def test_plain_template_becomes_tierA_builder(self, tmp_path):
        repo = _repo(tmp_path)
        rec, hdir = _gen(repo, "total_items")
        assert rec["status"] == "generated", rec
        assert rec["kind"] == "tierA" and rec["provenance"] == "mined"

    def test_path_template_becomes_tierB_path_node(self, tmp_path):
        repo = _repo(tmp_path)
        rec, hdir = _gen(repo, "count_lines", approve=True)
        assert rec["status"] == "generated", rec
        entry = _manifest(hdir)["entries"][_key(repo, "count_lines")]
        spec = json.loads((hdir / entry["builder"]).read_text())
        assert spec["args"][0]["type"] == "path"

    def test_cmd_target_deferred(self, tmp_path):
        repo = _repo(tmp_path)
        rec, hdir = _gen(repo, "run_cmd")
        assert rec["status"] == "skipped: cmd-deferred"
        assert not (hdir / "manifest.json").exists()


class TestLlmFallback:
    def test_tierA_via_mocked_backend(self, tmp_path, monkeypatch):
        repo = _repo(tmp_path)
        # Remove caller so mining finds nothing for total_items? Caller
        # has a site; instead target a fresh function defined inline:
        mod = repo / "mod.py"
        mod.write_text(MOD_SRC + "\n\ndef lonely(items: list):\n    return sum(items)\n")
        fake_code = ("```python\ndef build_input(n):\n"
                     "    return (([1] * n,), {})\n```\n")
        monkeypatch.setattr(
            llm, "generate_text",
            lambda *a, **kw: fake_code)
        # generate_harnesses imported its own llm_harness module object;
        # patch the same module object it references.
        import sys as _sys
        gh_llm = _sys.modules[gh.llm_harness.__name__]
        monkeypatch.setattr(gh_llm, "generate_text",
                            lambda *a, **kw: fake_code)
        rec, hdir = _gen(repo, "lonely")
        assert rec["status"] == "generated", rec
        assert rec["kind"] == "tierA" and rec["provenance"] == "llm"


class TestRefusalDisable:
    def test_two_bad_fit_refusals_disable(self, tmp_path):
        repo = _repo(tmp_path)
        mod = repo / "mod.py"
        sidecar = tmp_path / "runs.json"
        row = {"file": str(mod), "function": "total_plan",
               "harness_refused": "bad-fit", "provenance": None}
        sidecar.write_text(json.dumps({"rows": [row]}))
        counts = gh._refusal_counts([str(sidecar), str(sidecar)])
        # two distinct scan files refusing consecutively streaks to 2;
        # here the same file passed twice reads as two scans
        assert counts[f"{mod}::total_plan"] == 2
        rec, _hdir = _gen(repo, "total_plan",
                          refusals={f"{mod}::total_plan": 2})
        assert rec["status"] == "skipped: disabled-after-refusals"


class TestVariableSiteMining:
    def test_variable_assignment_converts_tierA(self, tmp_path):
        repo = _repo(tmp_path)
        mod = repo / "mod.py"
        mod.write_text(MOD_SRC + "\n\ndef total_items_var(items):\n    return sum(items)\n")
        (repo / "caller.py").write_text(textwrap.dedent('''\
            from mod import total_items_var


            def demo():
                items = [4, 5]
                total_items_var(items)
            '''))
        rec, hdir = _gen(repo, "total_items_var")
        assert rec["status"] == "generated", rec
        assert rec["kind"] == "tierA" and rec["provenance"] == "mined"

    def test_variable_constructor_converts_tierB(self, tmp_path):
        repo = _repo(tmp_path)
        (repo / "caller.py").write_text(textwrap.dedent('''\
            from mod import Plan, total_plan


            def demo():
                plan = Plan(safe=[1, 2, 3])
                total_plan(plan)
            '''))
        rec, hdir = _gen(repo, "total_plan", approve=True)
        assert rec["status"] == "generated", rec
        assert rec["kind"] == "tierB" and rec["provenance"] == "mined"

    def test_backend_unreachable_retried(self, tmp_path, monkeypatch):
        repo = _repo(tmp_path)
        mod = repo / "mod.py"
        mod.write_text(MOD_SRC + "\n\ndef lonely2(items: list):\n    return sum(items)\n")
        calls = {"n": 0}

        def _flaky(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise gh_llm.LlmBackendUnreachable("transient 404")
            return {"code": "def build_input(n):\n    return (([1] * n,), {})\n",
                    "model": "m", "prompt_sha": "x"}

        import sys as _sys
        gh_llm = _sys.modules[gh.llm_harness.__name__]
        monkeypatch.setattr(gh_llm, "propose_and_validate", _flaky)
        monkeypatch.setattr(gh.time, "sleep", lambda _s: None)
        rec, hdir = _gen(repo, "lonely2")
        assert rec["status"] == "generated", rec
        assert calls["n"] == 2


class TestMetaBackend:
    def test_meta_generate_text_uses_meta_api(self, monkeypatch):
        seen = {}

        def _fake_post(url, payload, timeout, headers=None):
            seen["url"] = url
            seen["payload"] = payload
            seen["auth_ok"] = bool(headers and headers.get("Authorization", "").startswith("Bearer "))
            return {"choices": [{"message": {"content": "hello"}}]}

        monkeypatch.setenv("MODEL_API_KEY", "test-dummy-key")
        monkeypatch.setattr(gh.llm_harness, "_post_json", _fake_post)
        out = gh.llm_harness.generate_text("meta", None, "prompt?", 5.0)
        assert out == "hello"
        assert seen["url"] == gh.llm_harness.META_URL
        assert seen["payload"]["model"] == "muse-ember-1.1"
        assert "max_tokens" not in seen["payload"]  # remote lanes uncapped
        assert seen["auth_ok"]
        assert gh.llm_harness.default_model("meta") == "muse-ember-1.1"

    def test_meta_backend_without_key_is_unreachable(self, monkeypatch):
        monkeypatch.delenv("META_API_KEY", raising=False)
        monkeypatch.delenv("MODEL_API_KEY", raising=False)
        import pytest as _pt
        with _pt.raises(gh.llm_harness.LlmBackendUnreachable):
            gh.llm_harness.generate_text("meta", None, "p", 1.0)


class TestChunkedResume:
    def test_limit_offset_and_skip_existing(self, tmp_path, monkeypatch,
                                            capsys):
        repo = _repo(tmp_path)
        calls = []

        def _fake(repo_, fp, fn, *a):
            calls.append((fp, fn))
            return {"status": "skipped", "kind": "", "provenance": ""}

        monkeypatch.setattr(gh, "generate_for_target", _fake)
        spec = f"{repo / 'mod.py'}::total_items"
        gh.main(["--repo", str(repo), "--target", spec,
                 "--target", f"{repo / 'mod.py'}::total_plan",
                 "--limit", "1"])
        assert len(calls) == 1
        calls.clear()
        # Pre-seed a manifest entry for total_items -> skipped cheaply.
        (repo / ".perf-gate" / "harnesses").mkdir(parents=True)
        key = gh.harness_store.entry_key(repo, str(repo / "mod.py"),
                                         "total_items")
        (repo / ".perf-gate" / "harnesses" / "manifest.json").write_text(
            json.dumps({"schema_version": 1, "entries": {key: {}}}))
        gh.main(["--repo", str(repo), "--target", spec,
                 "--target", f"{repo / 'mod.py'}::total_plan"])
        assert [fn for _fp, fn in calls] == ["total_plan"]
        assert "already-harnessed" in capsys.readouterr().out


class TestEndToEndReplay:
    def test_generated_harness_measures_offline(self, tmp_path):
        repo = _repo(tmp_path)
        rec, _hdir = _gen(repo, "total_plan", approve=True)
        assert rec["status"] == "generated"
        args = types.SimpleNamespace(
            min_n=10, max_n=400, n_measures=4, n_timings=2, n_repeats=1,
            timeout=60, trust_harnesses=True, no_harnesses=False,
            harness_dir=None, llm_harness=False)
        records: list = []
        row = gen._profile_big_o_field(
            str(repo / "mod.py"), "total_plan", {}, args, records)
        assert row["big_o_error"] == ""
        assert records[-1]["provenance"] == "harness"
