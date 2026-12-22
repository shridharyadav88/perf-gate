"""Tests for the ``target_resolution`` module shared by the profiling scripts.

Loaded the same way ``tests/test_profiling_scripts.py`` loads the profiler
scripts: via :mod:`importlib.resources` since the module lives under the
``skills/`` package-data tree rather than an importable package (its parent
directory, ``perf-gate``, contains a hyphen).
"""

from __future__ import annotations

import importlib.resources
import importlib.util
import subprocess
import textwrap
from pathlib import Path

import pytest


def _load_module(name: str, rel_path: str):
    pkg_skills = importlib.resources.files("perf_gate") / "skills"
    script_path = pkg_skills / rel_path
    spec = importlib.util.spec_from_file_location(name, str(script_path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_tr = _load_module(
    "_test_target_resolution", "perf-gate/scripts/profilers/target_resolution.py"
)

resolve_targets = _tr.resolve_targets
discover_functions = _tr.discover_functions
TargetResolutionError = _tr.TargetResolutionError


def _write(tmp_path: Path, name: str, source: str) -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(source))
    return path


@pytest.fixture
def two_func_file(tmp_path: Path) -> Path:
    return _write(
        tmp_path,
        "mod_a.py",
        """\
        def alpha(x):
            return x

        async def beta(x):
            return x

        class NotAFunction:
            def method(self):
                return 1

        def _gamma(x):
            return x
        """,
    )


@pytest.fixture
def other_file(tmp_path: Path) -> Path:
    return _write(tmp_path, "mod_b.py", "def delta(x):\n    return x\n")


class TestDiscoverFunctions:
    def test_finds_module_level_functions_only(self, two_func_file):
        names = discover_functions(str(two_func_file))
        assert set(names) == {"alpha", "beta", "_gamma"}
        assert "method" not in names

    def test_missing_file_raises(self):
        with pytest.raises(TargetResolutionError, match="File not found"):
            discover_functions("/nonexistent/path.py")

    def test_syntax_error_raises(self, tmp_path: Path):
        bad = _write(tmp_path, "bad.py", "def broken(:\n    pass\n")
        with pytest.raises(TargetResolutionError, match="Cannot parse"):
            discover_functions(str(bad))


class TestResolveTargetsFunction:
    def test_function_target(self, two_func_file):
        pairs = resolve_targets("function", file=str(two_func_file), func="alpha")
        assert pairs == [(str(two_func_file), "alpha")]

    def test_function_target_missing_args_raises(self):
        with pytest.raises(TargetResolutionError, match="requires --file and --func"):
            resolve_targets("function", file="x.py")


class TestResolveTargetsFile:
    def test_file_target_returns_all_functions(self, two_func_file):
        pairs = resolve_targets("file", file=str(two_func_file))
        assert set(pairs) == {
            (str(two_func_file), "alpha"),
            (str(two_func_file), "beta"),
            (str(two_func_file), "_gamma"),
        }

    def test_file_target_missing_file_raises(self):
        with pytest.raises(TargetResolutionError):
            resolve_targets("file", file="/nonexistent/path.py")


class TestResolveTargetsFiles:
    def test_files_target_spans_multiple_files(self, two_func_file, other_file):
        pairs = resolve_targets("files", files=[str(two_func_file), str(other_file)])
        funcs = {name for _, name in pairs}
        assert funcs == {"alpha", "beta", "_gamma", "delta"}

    def test_files_target_requires_files(self):
        with pytest.raises(TargetResolutionError, match="requires --files"):
            resolve_targets("files")


class TestResolveTargetsRepo:
    def test_repo_target_walks_directory(self, tmp_path: Path, two_func_file, other_file):
        pairs = resolve_targets("repo", repo=str(tmp_path))
        funcs = {name for _, name in pairs}
        assert funcs == {"alpha", "beta", "_gamma", "delta"}

    def test_repo_target_excludes_test_files(self, tmp_path: Path):
        _write(tmp_path, "test_something.py", "def should_not_appear():\n    pass\n")
        _write(tmp_path, "real.py", "def keep_me():\n    pass\n")
        pairs = resolve_targets("repo", repo=str(tmp_path))
        funcs = {name for _, name in pairs}
        assert funcs == {"keep_me"}

    def test_repo_target_missing_dir_raises(self):
        with pytest.raises(TargetResolutionError, match="Repository path not found"):
            resolve_targets("repo", repo="/nonexistent/dir")


class TestResolveTargetsCommit:
    def _init_repo_with_commit(self, tmp_path: Path) -> Path:
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=tmp_path, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
        _write(tmp_path, "committed.py", "def committed_func(x):\n    return x\n")
        subprocess.run(["git", "add", "committed.py"], cwd=tmp_path, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)
        return tmp_path

    def test_commit_target_resolves_root_commit(self, tmp_path: Path):
        repo = self._init_repo_with_commit(tmp_path)
        pairs = resolve_targets("commit", commit="HEAD", repo=str(repo))
        assert any(name == "committed_func" for _, name in pairs)

    def test_commit_target_requires_commit(self):
        with pytest.raises(TargetResolutionError, match="requires --commit"):
            resolve_targets("commit", repo=".")

    def test_commit_target_bad_ref_raises(self, tmp_path: Path):
        repo = self._init_repo_with_commit(tmp_path)
        with pytest.raises(TargetResolutionError, match="Cannot resolve commit"):
            resolve_targets("commit", commit="not-a-real-ref", repo=str(repo))


def test_unknown_target_type_raises():
    with pytest.raises(TargetResolutionError, match="Unknown target-type"):
        resolve_targets("bogus")


class TestPlainLoadRegistersModule:
    """Regression: plain file-location load must register the module in
    ``sys.modules`` BEFORE exec. ``dataclasses._is_type`` looks the class's
    module up via ``sys.modules.get(cls.__module__).__dict__``; without
    registration every @dataclass-bearing target crashed both profiler
    lanes with "'NoneType' object has no attribute '__dict__'" (346 lane
    errors in the 2026-12-21 weekly trend run)."""

    def test_dataclass_module_loads_via_plain_path(self, tmp_path: Path):
        path = _write(
            tmp_path,
            "with_dataclass.py",
            """\
            from dataclasses import dataclass


            @dataclass
            class Plan:
                name: str
                hits: int = 0


            def total(plan):
                return plan.hits + len(plan.name)
            """,
        )
        mod = _tr.load_module_at_path(str(path), module_name="_test_dc_load")
        assert mod.total(mod.Plan("abc", 4)) == 7

    def test_failed_exec_leaves_no_stale_entry(self, tmp_path: Path):
        path = _write(tmp_path, "boom.py", "raise RuntimeError('boom')\n")
        with pytest.raises(RuntimeError, match="boom"):
            _tr.load_module_at_path(str(path), module_name="_test_boom_load")
        import sys

        assert "_test_boom_load" not in sys.modules
