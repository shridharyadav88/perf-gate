# perf-gate

A deterministic performance gate for Python with two first-class modes:
a diff-scoped pre-merge gate (profiles only the functions your diff
touches and fails the PR solely on measured, introduced regressions)
and a whole-repo baseline scan for trend comparisons. It proposes mechanical fixes for the cheap,
certain cases. What it does not do: find architectural problems (N+1
queries, missing indexes, chatty RPCs) — those need production telemetry,
and this tool will never claim otherwise.

- **Diff-scoped PR gate** — `pr_gate.py --base <sha>`: touched functions
  profiled on both sides (base in an isolated worktree); rank worsening
  (except sub-millisecond fit flaps and rank worsenings an ABAB
  re-measure does not confirm, which advise) and newly-introduced
  tier0 fail, drift advises as one SUSPECT-DRIFT summary when it piles
  up uniformly, unmeasurable targets skip
- **Empirical Big-O curve fitting** via `big-O`, **line hotspots** via
  `line_profiler`, **measured heat lane** via cProfile share ranking
- **Mechanical tier0 fixes** — 19 deterministic tiers applied by
  `apply_and_verify.py`, kept only if the gain clears both the 10%
  relative margin and a predeclared absolute floor on an ABAB-interleaved
  representative-workload bench (`--bench-cmd`), with byte-identical
  output on the equivalence oracle (`--equiv-cmd`); otherwise the
  pre-apply bytes are restored. Blocked before/after bench sets are
  not used: load drift between sets can fake verdicts.
- **Whole-repo baseline mode** — the same pipeline over `--target-type
  repo` (uncapped with `--max-targets 0`), stamped with its scan scope;
  `regression_gate.py` refuses cross-scope comparisons and reports
  missing/unmeasured rows as UNKNOWN, never improvements. Scans print a
  `# coverage:` measured-vs-unmeasured tally.
- **Self-eval controls** — a versioned +/- control set
  (`tests/controls/cases.json`) replayed in CI on releases and gate or
  profiler-dependency changes, so the gate's own verdicts stay honest.
  The suite also plants seeded regressions (complexity-rank worsening,
  a new tier0 pattern, an ~8x hotspot drift, and an identical-code
  control) through the real profile → classify → compare pipeline and
  asserts each is caught — recall is measured, not assumed.
- **Learned advisory detectors** — static hints learned from measured
  incidents, each with a precision corpus and a removal trigger:
  `dynamic_regex_in_loop` (pattern built from a loop variable) and
  `double_scan` (the same text fully regex-scanned at multiple sites in
  one function — fuse only after measuring, fusion can also lose).
  Advisory only, never blocks, never auto-rewrites.
- **Saved input harnesses** — for functions whose inputs the probe
  search cannot synthesize (dataclass objects, AST nodes, file
  paths), `generate_harnesses.py` builds validated input builders
  once (mined call sites first, opt-in LLM fallback), saved under
  `.perf-gate/harnesses/` in the target repo (hash-pinned manifest,
  Tier-B approval + `--trust-harnesses` gate). Later scans replay
  them at zero token cost with provenance `harness` in the inputs
  sidecar; tampered/stale entries refuse fail-closed to the probe
  search.
- Deterministic lanes are stdlib only, zero tokens; the small-model input
  synthesis fallback is opt-in (`--llm-harness`)

Current release: **0.2.1** — see [CHANGELOG.md](CHANGELOG.md).

- **Empirical Big-O curve fitting** via `big-O`
- **Line-by-line operation profiling** via `line_profiler`
- **Execution pipeline** — `generate_baseline_csv.py` → classifier →
  `render_action_list.py` Markdown action list (Fix-now / Review /
  By-design-errors / Ruff PERF)
- **Measured heat lane** — `profile_heat.py` ranks functions by cProfile
  cumulative-time share; Review sorts heat-first, reachability second;
  heat-visible dark rows surface as the harness-priority queue
- **Mechanical tier0 fixes** — 19 deterministic tiers (regex/re-call/
  accumulator/invariant hoists, PERF401/402/403, str-join/sum/set, consumer
  debracketing, sorted-minmax, literal membership, list-cast drops, lazy
  logging, dict-keys iteration, async sleep, enumerate, re.search,
  try/except hoisting) applied by `apply_and_verify.py`, kept only if an
  ABAB-interleaved bench re-measure clears the 10% margin and the
  absolute floor, with byte-identical equivalence output; else
  pre-apply bytes restored
- **Quality-gated optimization loop** — refactor → test → re-profile with
  `regression_gate.py` for CI

See [ARCHITECTURE.md](./ARCHITECTURE.md) for the full build spec and the
as-built record (Section 12).
- **One-command installer** (`install-agent-skills`) deploys skills into any
  repository's `.agents/skills/` directory
- **Open Standard compliant** — every skill ships a `SKILL.md` frontmatter
  recognized by Claude Code, Cursor, Gemini CLI, and Codex CLI

## Quick Start

```bash
# 1. Install build tooling
pip install build

# 2. Build the wheel
python3 -m build

# 3. Install from the local wheel
pip install dist/perf_gate-0.1.0-py3-none-any.whl

# 4. Deploy skills into your current project
install-agent-skills

# 5. Verify
ls .agents/skills/perf-gate/
```

A second `install-agent-skills` run creates a timestamped backup of the
existing install rather than overwriting silently.

---

## Usage for AI Agents

Once deployed, agents discover the skill under `.agents/skills/` and load
the `SKILL.md` frontmatter:

```yaml
---
name: perf-gate
description: Profiles Python code using Big-O scaling and line hit counts with
  an automated corrective unit-test verification loop.
---
```

| Agent       | Discovery path                |
| ----------- | ----------------------------- |
| Claude Code | `.agents/skills/perf-gate/SKILL.md` |
| Cursor      | `.agents/skills/perf-gate/SKILL.md` |
| Gemini CLI  | `.agents/skills/perf-gate/SKILL.md` |
| Codex CLI   | `.agents/skills/perf-gate/SKILL.md` |

### Profiling Scripts

```bash
SK=.agents/skills/perf-gate/scripts

# Big-O empirical estimation
python3 $SK/profilers/run_big_o.py \
  --file src/my_module.py --func process_records

# Line-by-line operation-hit profiling
python3 $SK/profilers/run_line_profile.py \
  --file src/my_module.py --func process_records

# With custom arguments (line profiler only)
python3 $SK/profilers/run_line_profile.py \
  --file src/my_module.py --func process_records \
  --call-args '[1000, {"mode": "strict"}]'
```

### Full Pipeline (scan → classify → action list)

```bash
SK=.agents/skills/perf-gate/scripts

# 1. Baseline CSV: Big-O + line hotspots for every function in scope
python3 $SK/generate_baseline_csv.py --target-type file \
  --file src/my_module.py --output baseline.csv

# Whole-repo baseline (the other first-class mode: trend comparisons run
# the same uncapped scope on both sides so the CSVs stay comparable --
# regression_gate refuses cross-scope comparisons)
python3 $SK/generate_baseline_csv.py --target-type repo --repo . \
  --max-targets 0 --output baseline_<sha>.csv

# 2. Deterministic tier routing (tier0 mechanical / tier1 review / tier2)
python3 $SK/classify_findings.py --input baseline.csv \
  --output classified.csv

# 2b. Two-baseline regression comparison (fixed scopes; missing or
# unmeasured rows report UNKNOWN, never improvements)
python3 $SK/regression_gate.py --baseline base_classified.csv \
  --current head_classified.csv

# 3a. Optional: measured heat lane (cProfile share ranking for Review)
python3 -m cProfile -o heat.prof src/my_workload.py
python3 $SK/profile_heat.py --profile heat.prof --json > heat.json

# 3b. Optional: repo-wide lanes (ruff PERF, call-graph reachability)
python3 $SK/ruff_perf.py --files $(find src -name '*.py') \
  --json > ruff.json
python3 $SK/detectors/reachability.py --repo . --json > reach.json

# 4. Render the Markdown action list
python3 $SK/render_action_list.py --input classified.csv \
  --heat heat.json --ruff ruff.json --reachability reach.json
```

### Apply a Tier0 Fix (keep-or-revert)

```bash
SK=.agents/skills/perf-gate/scripts

# Preview only — never writes
python3 $SK/apply_and_verify.py --file src/my_module.py \
  --func process_records --tier auto --dry-run --diff

# Apply; kept only if it clears the relative margin AND the absolute
# floor on an ABAB-interleaved bench re-measure (old/new states alternate
# per round; drift hits both sides symmetrically), otherwise restored.
# --equiv-cmd must print byte-identical stdout before and after.
python3 $SK/apply_and_verify.py --file src/my_module.py \
  --func process_records --tier auto \
  --min-absolute-us 50 \
  --bench-cmd "python3 src/my_workload.py --check" \
  --equiv-cmd "python3 -m pytest tests/fixtures -q"
```

---

## CLI Reference

```
install-agent-skills [--target PATH] [--skill NAME] ...
```

| Flag               | Description                                          |
| ------------------ | ---------------------------------------------------- |
| `--target PATH`    | Destination directory (default: `<cwd>/.agents/skills`) |
| `--skill NAME`     | Install only this skill (repeatable; default: all)   |
| `--force`          | Overwrite without creating a backup                  |
| `--dry-run`        | Preview what would be installed (no filesystem changes) |
| `-v`, `--verbose`  | Enable debug logging                                 |
| `--version`        | Show version and exit                                |

Exit codes:
- `0` — success
- `1` — error (missing resources, copy failure, zero skills found)

---

## Adding a New Skill

1. Create the skill directory:
   ```
   src/perf_gate/skills/<skill-name>/
   ├── SKILL.md          # required — open-standard frontmatter
   ├── scripts/          # optional — executable helpers
   └── templates/        # optional — output templates
   ```

2. Register the skill in `src/perf_gate/__init__.py`:
   ```python
   BUNDLED_SKILLS = {
       "perf-gate": "skills/perf_gate",
       "my-new-skill": "skills/my_new_skill",    # ← add this line
   }
   ```

3. Bump the version in `pyproject.toml`.

4. Rebuild the wheel and re-run `install-agent-skills`.

All registered skills must ship a valid `SKILL.md` with `name:` and
`description:` fields — the CLI validates this before installing.

---

## Development

```bash
# Editable install with dev dependencies
pip install -e ".[dev]"

# Run tests
pytest -v

# Lint
ruff check .

# Build wheel
python3 -m build
```

---

## Versioning & Dependency Policy

Runtime dependencies use **floor + ceiling pins** to prevent silent API
breakage:

| Package          | Pin                    |
| ---------------- | ---------------------- |
| `big-O`          | `>=0.10.0,<0.12`      |
| `line-profiler`  | `>=4.1.0,<6`          |

Python compatibility: **3.9 – 3.14**.

---

## Troubleshooting

**`line-profiler` fails to install on Python 3.14**
Prebuilt wheels exist for macOS arm64/x86_64, Linux, and Windows on
CPython 3.8–3.14. If you see a compilation error, upgrade pip:
```bash
pip install --upgrade pip
```

**`big-O` fails with "takes X positional arguments"**
The `big-O` library expects the target function to accept a single positional
argument (a list of generated integers). Wrap multi-argument functions before
profiling, or use `run_line_profile.py` for those cases.

**`.agents/` should not be committed**
The `.agents/skills/` directory is a generated artifact — add `.agents/` to
your `.gitignore`.

---

## License

MIT — see [LICENSE](./LICENSE).
