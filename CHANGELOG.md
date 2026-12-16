# Changelog

## 0.2.0 — 2026-12-16

First tagged release. Three council-reviewed change sets since 0.1.0:

### Keep-gate hardening (UX-R01, #1)
- Absolute keep floor (`--min-absolute-us`): a large relative win on a
  microsecond baseline no longer keeps a rewrite.
- Representative-workload bench gate (`--bench-cmd`) and output-equivalence
  gate (`--equiv-cmd`, byte-identical or revert) in `apply_and_verify.py`.
- Baseline scans report a measured-vs-unmeasured coverage tally
  (`# coverage:` on stderr + sidecar meta).

### Self-eval, trend comparability, learned detector (UX-R02, #2)
- `regression_gate.py`: missing, failed, or unmeasured rows are UNKNOWN,
  never improvements (previously a missing row read as resolved).
- Versioned self-eval controls (`tests/controls/cases.json`): known
  noise-keeps must reject, a faster-but-wrong patch must fail equivalence,
  a seeded regression must be caught; replayed in CI on releases and
  gate/dependency changes.
- Scan-scope stamps in CSV preambles; cross-scope comparisons refused.
- Advisory `dynamic_regex_in_loop` static detector with a precision
  corpus and removal trigger (never blocks, never escalates).
- README documents both first-class modes: diff-scoped PR gate and
  whole-repo baseline.

### ABAB bench measurement (N1, #3)
- Bench lane alternates old/new states round-by-round; per-side CV and
  paired-delta 95% CI reported (blocked sets swung ±30% on shared boxes,
  wider than the keep margin).
- `pr_gate.py`: same static tier0 tier on both sides of an unmeasurable
  base row is pre-existing debt, not newly introduced.

Known issues: 3 pre-existing test failures under Python 3.14
(bytecode-audit disassembler drift x2, GIL probe x1); suite green on 3.12 CI.
