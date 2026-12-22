# Changelog

## Unreleased

- Coverage: adapter search resolves annotations via `get_type_hints`
  (dataclass/enum siblings construct instead of `0`-fills), ranks
  path/file-named params last as scale targets, and gives unannotated
  `node`/`tree` params an AST shape candidate (#11).
- Saved AI/mined input harnesses (#12, #13): `generate_harnesses.py`
  builds validated input builders once (mined call sites first, LLM
  fallback budget-capped) into a committed `.perf-gate/harnesses/`
  manifest; scans replay them offline behind a trust gate with
  hash/signature verification, Tier-B approval, bad-fit tripwire,
  and fit-consistency checks — lifting measurable coverage on
  object/path-shaped params at zero recurring token cost.

## 0.2.1 — 2026-12-22

- Advisory `double_scan` detector (#5): flags functions that fully
  regex-scan the same text at multiple sites (count passes + sample
  rescans). Detection only — fusion wins are site-specific (+37%
  measured on one hot site, -76% on another), so it advises measuring
  first and never auto-rewrites.
- Seeded-regression benchmark deflake: rank seed uses Python-level loops
  on both sides so the O(n²) worsening survives curve fitting on fast
  machines.
- Coverage fixes from the 2026-12-21 weekly-trend post-mortem (#6–#9):
  the module loader now registers plain-loaded targets in `sys.modules`
  before exec (dataclass-bearing modules no longer crash both lanes at
  load); synthesis fills match annotated shapes (`list[str]` as strings,
  `ast.AST` params as scaled trees, `Path` params); rank changes between
  sub-millisecond fits advise as suspected flaps instead of failing;
  uniform hotspot drift across ≥20 rows collapses to one SUSPECT-DRIFT
  summary with per-row lines preserved.
- Optional `--confirm-rank` in `regression_gate.py` (#10): ABAB
  re-measures each rank-worsening failure against the baseline-preamble
  commit; unconfirmed worsenings downgrade to advisory instead of
  blocking.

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
- Seeded-regression benchmark (#4): planted regressions (rank
  worsening, new tier0, hotspot drift, identical-code control) run
  through the real pipeline in CI — recall measured, not assumed.

Known issues: none. Suite green on 3.12 CI and 3.14.
