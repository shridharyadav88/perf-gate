"""Tests for the double_scan advisory detector (static_audit, G2 follow-up).

Learned from the N6 trigger scan: the same text fully regex-scanned at
multiple sites in one function (counts in generator passes + a sample
rescan). Advisory only -- fusion measured +37% on one hot site and -76%
on another, so this detector says 'measure here', never 'rewrite here'.
Precision corpus: single-pass functions and different-text scans must
produce zero hints.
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


audit = _load_module("_test_dblscan", "perf-gate/scripts/detectors/static_audit.py")
clf = _load_module("_test_dblscan_clf", "perf-gate/scripts/classify_findings.py")

KIND = "double_scan"


def _hints(source):
    return [h for h in audit.analyze_source(source).hints if h.kind == KIND]


class TestPositives:
    def test_chatbot_reply_shape(self):
        # counts via two generator passes + conditional sample rescan.
        src = (
            "def count_matches(s, rx): ...\n"
            "def uniq_samples(s, rx, k): ...\n"
            "ERR = []\nWARN = []\n"
            "def f(C):\n"
            "    err = sum(count_matches(C['text'], rx) for rx in ERR)\n"
            "    warn = sum(count_matches(C['text'], rx) for rx in WARN)\n"
            "    if err + warn >= 1:\n"
            "        return True, uniq_samples(C['text'], 'x', 4)\n"
            "    return False, []\n"
        )
        hits = _hints(src)
        assert len(hits) == 1 and hits[0].func_name == "f"

    def test_count_plus_sample_rescan(self):
        # participial shape: one full count pass + conditional rescan.
        src = (
            "def count_matches(s, rx): ...\n"
            "def uniq_samples(s, rx, k): ...\n"
            "def f(C):\n"
            "    n = count_matches(C['text'], 'p')\n"
            "    if n >= 3:\n"
            "        return True, uniq_samples(C['text'], 'p', 2)\n"
            "    return False, []\n"
        )
        assert len(_hints(src)) == 1

    def test_three_re_scan_sites(self):
        src = (
            "import re\n"
            "def f(s):\n"
            "    a = re.findall('x', s)\n"
            "    b = re.search('y', s)\n"
            "    c = re.sub('z', '', s)\n"
            "    return a, b, c\n"
        )
        assert len(_hints(src)) == 1


class TestNearMissNegatives:
    def test_single_count_only(self):
        src = (
            "def count_matches(s, rx): ...\n"
            "def f(C):\n"
            "    return count_matches(C['text'], 'p')\n"
        )
        assert _hints(src) == []

    def test_two_counts_different_texts(self):
        src = (
            "def count_matches(s, rx): ...\n"
            "def f(C):\n"
            "    a = count_matches(C['text'], 'p')\n"
            "    b = count_matches(C['other'], 'q')\n"
            "    return a + b\n"
        )
        assert _hints(src) == []

    def test_fused_single_pass(self):
        src = (
            "import re\n"
            "def f(s):\n"
            "    return [m.group(0) for m in re.finditer('p', s)]\n"
        )
        assert _hints(src) == []

    def test_samples_only(self):
        src = (
            "def uniq_samples(s, rx, k): ...\n"
            "def f(C):\n"
            "    return uniq_samples(C['text'], 'p', 2)\n"
        )
        assert _hints(src) == []

    def test_count_and_samples_different_texts(self):
        src = (
            "def count_matches(s, rx): ...\n"
            "def uniq_samples(s, rx, k): ...\n"
            "def f(C):\n"
            "    n = count_matches(C['text'], 'p')\n"
            "    return n, uniq_samples(C['other'], 'p', 2)\n"
        )
        assert _hints(src) == []


class TestClassifierSurface:
    def test_hint_surfaces_advisory_never_escalates(self, tmp_path):
        mod = tmp_path / "m.py"
        mod.write_text(
            "def count_matches(s, rx):\n    return 0\n"
            "def uniq_samples(s, rx, k):\n    return []\n"
            "def scan(C):\n"
            "    n = count_matches(C['text'], 'p')\n"
            "    if n >= 3:\n"
            "        return True, uniq_samples(C['text'], 'p', 2)\n"
            "    return False, []\n"
        )
        row = {"file": str(mod), "function": "scan",
               "empirical_big_o": "Linear", "complexity_rank": "2",
               "big_o_error": "", "total_hits": "", "total_hotspot_time_us": "",
               "top_hotspot_pct_time": "", "top_hotspot_line": "",
               "top_hotspot_source": "", "line_profile_error": "",
               "tier": "", "tier_detail": ""}
        clf.classify_rows([row])
        assert row["tier"] == "tier1_review"
        assert "multiple regex scans" in row["tier_detail"]
        assert "advisory" in row["tier_detail"]
