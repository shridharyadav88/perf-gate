"""Tests for the G2 learned-pattern detector: dynamic_regex_in_loop.

Precision-first corpus: the detector was learned from a measured case
(per-iteration pattern construction burning 56% of a run). Per the G2
policy it must produce ZERO hits on the near-miss negatives below --
constant patterns (re cache absorbs them), loop-invariant patterns built
before the loop, shadowed `re` bindings, and dynamic patterns outside
loops. Any near-miss regression is the rule's removal trigger.
"""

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


audit = _load_module("_test_dynrx", "perf-gate/scripts/detectors/static_audit.py")
clf = _load_module("_test_dynrx_clf", "perf-gate/scripts/classify_findings.py")

KIND = "dynamic_regex_in_loop"


def _hints(source):
    return [h for h in audit.analyze_source(source).hints if h.kind == KIND]


class TestPositives:
    def test_concat_escape_in_loop(self):
        # The original measured pattern shape.
        src = (
            "import re\n"
            "def scan(text, words):\n"
            "    for w in words:\n"
            "        n = len(re.findall(r'(?:^|[^A-Za-z-])' + re.escape(w)"
            " + r'(?:[^A-Za-z-]|$)', text, re.I))\n"
        )
        hits = _hints(src)
        assert len(hits) == 1 and hits[0].func_name == "scan"

    def test_fstring_pattern_in_loop(self):
        src = (
            "import re\n"
            "def f(s, words):\n"
            "    for w in words:\n"
            "        re.search(f'^{w}$', s)\n"
        )
        assert len(_hints(src)) == 1

    def test_compile_of_loop_var(self):
        src = (
            "import re\n"
            "def f(s, pats):\n"
            "    for p in pats:\n"
            "        re.compile(p)\n"
        )
        hits = _hints(src)
        assert len(hits) == 1 and hits[0].symbol == "re.compile"

    def test_tuple_loop_var(self):
        src = (
            "import re\n"
            "def f(s, pairs):\n"
            "    for name, pat in pairs:\n"
            "        re.findall(pat, s)\n"
        )
        assert len(_hints(src)) == 1

    def test_comprehension(self):
        src = (
            "import re\n"
            "def f(s, words):\n"
            "    return [re.findall(w, s) for w in words]\n"
        )
        assert len(_hints(src)) == 1

    def test_aliased_import(self):
        src = (
            "import re as rx\n"
            "def f(s, words):\n"
            "    for w in words:\n"
            "        rx.search(w, s)\n"
        )
        assert len(_hints(src)) == 1

    def test_direct_import(self):
        src = (
            "from re import findall\n"
            "def f(s, words):\n"
            "    for w in words:\n"
            "        findall(w, s)\n"
        )
        hits = _hints(src)
        assert len(hits) == 1 and hits[0].symbol == "re.findall"


class TestNearMissNegatives:
    def test_constant_pattern_in_loop(self):
        src = (
            "import re\n"
            "def f(s, xs):\n"
            "    for x in xs:\n"
            "        re.findall(r'\\s+', x)\n"
        )
        assert _hints(src) == []

    def test_constant_concat_in_loop(self):
        src = (
            "import re\n"
            "def f(s, xs):\n"
            "    for x in xs:\n"
            "        re.findall(r'a' + r'b', x)\n"
        )
        assert _hints(src) == []

    def test_invariant_pattern_built_before_loop(self):
        src = (
            "import re\n"
            "def f(s, xs, pre):\n"
            "    pat = re.escape(pre)\n"
            "    for x in xs:\n"
            "        re.findall(pat, x)\n"
        )
        assert _hints(src) == []

    def test_shadowed_re_parameter(self):
        src = (
            "def f(re, s, words):\n"
            "    for w in words:\n"
            "        re.findall(w, s)\n"
        )
        assert _hints(src) == []

    def test_shadowed_re_local_assignment(self):
        src = (
            "import re\n"
            "def f(s, words):\n"
            "    re = make_regex()\n"
            "    for w in words:\n"
            "        re.findall(w, s)\n"
        )
        assert _hints(src) == []

    def test_dynamic_pattern_outside_loop(self):
        src = (
            "import re\n"
            "def f(s, w):\n"
            "    return re.findall(w, s)\n"
        )
        assert _hints(src) == []

    def test_while_loop_mutated_local_not_flagged(self):
        # Documented v1 blind spot: no loop variable to key on.
        src = (
            "import re\n"
            "def f(s, words):\n"
            "    i = 0\n"
            "    while i < len(words):\n"
            "        re.findall(words[i], s)\n"
            "        i += 1\n"
        )
        assert _hints(src) == []


class TestClassifierSurface:
    def test_hint_surfaces_advisory_on_tier1_never_escalates(self, tmp_path):
        mod = tmp_path / "m.py"
        mod.write_text(
            "import re\n"
            "def scan(text, words):\n"
            "    return [re.compile(w).findall(text) for w in words]\n"
        )
        row = {"file": str(mod), "function": "scan",
               "empirical_big_o": "Linear", "complexity_rank": "2",
               "big_o_error": "", "total_hits": "", "total_hotspot_time_us": "",
               "top_hotspot_pct_time": "", "top_hotspot_line": "",
               "top_hotspot_source": "", "line_profile_error": "",
               "tier": "", "tier_detail": ""}
        clf.classify_rows([row])
        assert row["tier"] == "tier1_review"  # advisory only, no escalation
        assert "dynamic regex in loop" in row["tier_detail"]
        assert "advisory" in row["tier_detail"]
