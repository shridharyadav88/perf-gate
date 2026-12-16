"""Static AST performance audit: nested loops + in-loop global attribute loads.

Pure static analysis (never executes or writes files). Produces an
:class:`AuditPlan` of warn-level hints, so results can feed
``classify_findings.py`` and CSV reporting directly instead of being printed.

Two checks, both version-agnostic (``ast`` behavior is stable across the
supported 3.9+ range):

* ``nested_loop`` -- a ``for``/``async for``/``while`` loop nested inside
  another loop (O(N*M) scaling risk).
* ``attr_cache`` -- a read of ``<root>.<attr>`` inside a loop where *root*
  is a known module/global alias (default ``math``/``np``/``sys``,
  configurable). Such loads pay global/dict lookup on every iteration and
  are cheap to hoist to a local before the loop.
* ``dynamic_regex_in_loop`` -- a pattern built from a loop variable inside
  the loop (``re.findall("(?:" + re.escape(w) + ")", text)`` for ``w`` in
  words). Each iteration constructs a fresh pattern string, defeating the
  ``re`` compile cache -- one measured case burned 56% of a whole run on
  recompilation. Advisory only: heat is unverified until measured.
* ``double_scan`` -- the same text expression is fully regex-scanned at
  three or more call sites in one function, or scanned once for a count
  and again for samples (``count_matches`` + ``uniq_samples`` on the same
  text). Fusing into one pass can win big (measured +37% on one hot site)
  or lose (measured -76% where merged-pattern overhead dominates) --
  which is why this is detection-only advice to measure first, never an
  automatic rewrite.

Learned-pattern policy for ``dynamic_regex_in_loop`` (G2): this rule was
added because the pattern recurred (the measured 56% case plus the tier0
re_call flags pointing at the same functions), not generated per fix. It
may only ever advise -- it never escalates a tier and never blocks a merge
(the gate fails PRs solely on measured, introduced regressions). Precision
bar: zero false positives on the near-miss corpus in
``tests/test_dynamic_regex_detector.py`` (constant patterns the cache
absorbs, loop-invariant patterns, shadowed ``re`` bindings). Removal
trigger: any near-miss regression, or hit-rate on labelled corpora below
100% precision over 20 sampled hits -- suspend the rule until fixed.

Deliberately NOT flagged (near-miss negatives, covered by tests):

* attribute access on locals, arguments, or loop variables (``item.name``)
  -- only configured roots are candidates;
* stores/deletes (``obj.attr = x``) -- recorded in ``skipped``, never as a
  hint, since caching does not apply to writes;
* loops inside a nested ``def`` -- attributed to the inner function, never
  counted as nested inside the outer one.

Static hints are advisory only: they never escalate a finding's tier by
themselves (no execution evidence). The classifier surfaces them on
``tier1_review`` rows; ``tier0``/``tier2``/``not_actionable`` rows are
untouched.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tier_gate import fingerprint as _fingerprint  # noqa: E402

DEFAULT_CACHED_ATTR_ROOTS = frozenset({"math", "np", "sys"})

_LOOP_NODES = (ast.For, ast.AsyncFor, ast.While)
_FUNC_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass
class AuditHint:
    """One warn-level static finding, attributed to its innermost function."""

    func_name: str
    lineno: int
    col: int
    kind: str  # "nested_loop" | "attr_cache" | "dynamic_regex_in_loop"
    detail: str
    symbol: str = ""  # e.g. "math.pi" for attr_cache; "" otherwise

    @property
    def fingerprint(self) -> str:
        """Stable identity (P5): same hint after a line shift, same print."""
        return _fingerprint(self.kind, self.func_name, self.detail)


@dataclass
class AuditSkipped:
    """A candidate examined and dismissed, with the reason -- never acted on."""

    func_name: str
    lineno: int
    reason: str


@dataclass
class AuditPlan:
    hints: list[AuditHint] = field(default_factory=list)
    skipped: list[AuditSkipped] = field(default_factory=list)


def _iter_scope_nodes(tree: ast.AST):
    """Yield every node in *tree*, pruning nested function scopes.

    Loops inside a nested ``def`` belong to that function, so the outer
    analysis must not see them (neither as loop depth nor as nesting
    evidence). Class bodies execute inline and are NOT pruned.
    """
    stack = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, _FUNC_NODES) and node is not tree:
            continue
        stack.extend(ast.iter_child_nodes(node))
        yield node


def _target_names(target: ast.AST) -> list[str]:
    """Plain variable names bound by a loop/comprehension target."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Starred):
        return _target_names(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        _tn = _target_names  # local alias: avoid a global load per element
        for elt in target.elts:
            names.extend(_tn(elt))
        return names
    return []


_RE_METHODS = frozenset({
    "compile", "findall", "finditer", "search", "match", "fullmatch",
    "sub", "subn", "split",
})


def _collect_re_bindings(tree: ast.AST, func_node) -> tuple[frozenset, dict]:
    """Resolve ``re`` bindings visible inside one function scope.

    Returns (module aliases, {local name: re attribute}) minus any name
    shadowed by a parameter or a local store -- calls through a shadowed
    ``re`` are never flagged (precision first). Module-level imports are
    collected with nested function scopes pruned; function-local imports
    come from the function's own scope.
    """
    aliases: set[str] = set()
    direct: dict[str, str] = {}

    def _scan_imports(node: ast.AST, prune_funcs: bool) -> None:
        _func_nodes = _FUNC_NODES
        _ast = ast
        stack = [node]
        while stack:
            cur = stack.pop()
            if prune_funcs and isinstance(cur, _func_nodes) and cur is not node:
                continue
            if isinstance(cur, _ast.Import):
                for alias in cur.names:
                    if alias.name == "re" or alias.name.startswith("re."):
                        aliases.add(alias.asname or "re")
            elif isinstance(cur, _ast.ImportFrom) and cur.module == "re":
                for alias in cur.names:
                    direct[alias.asname or alias.name] = alias.name
            stack.extend(ast.iter_child_nodes(cur))

    _scan_imports(tree, prune_funcs=True)
    _scan_imports(func_node, prune_funcs=False)

    shadowed: set[str] = set()
    args = func_node.args
    for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
        shadowed.add(arg.arg)
    if args.vararg:
        shadowed.add(args.vararg.arg)
    if args.kwarg:
        shadowed.add(args.kwarg.arg)
    _iter_scope = _iter_scope_nodes
    _ast = ast
    for node in _iter_scope(func_node):
        if isinstance(node, _ast.Name) and isinstance(node.ctx, _ast.Store):
            shadowed.add(node.id)
    aliases -= shadowed
    direct = {k: v for k, v in direct.items() if k not in shadowed}
    return frozenset(aliases), direct


def _pattern_references(expr: ast.AST, names: set[str]) -> bool:
    """True when *expr* mentions any name in *names* (nested included)."""
    return any(isinstance(n, ast.Name) and n.id in names
               for n in ast.walk(expr))


class _FuncAuditor(ast.NodeVisitor):
    """Collect hints for one function body (nested ``def``s excluded)."""

    def __init__(self, func_name: str, cached_attr_roots: frozenset, plan: AuditPlan,
                 re_aliases: frozenset = frozenset(),
                 re_direct: dict | None = None):
        self._func_name = func_name
        self._roots = cached_attr_roots
        self._plan = plan
        self._in_loop = 0
        self._warned_loops: set[tuple[int, int]] = set()
        self._loop_vars: list[set[str]] = []
        self._re_aliases = re_aliases
        self._re_direct = re_direct or {}
        # double_scan sites: ast.dump(text-arg) -> [(lineno, site_kind)]
        self._scan_sites: dict[str, list[tuple[int, str]]] = {}

    # -- loop tracking --------------------------------------------------------

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        return  # nested def: analyzed separately under its own name

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        return  # nested def: analyzed separately under its own name

    def _enter_loop(self, node: ast.For | ast.AsyncFor | ast.While,
                    var_names: frozenset = frozenset()) -> None:
        self._in_loop += 1
        self._loop_vars.append(set(var_names))
        self.check_complexity(node)
        self.generic_visit(node)
        self._loop_vars.pop()
        self._in_loop -= 1

    def visit_For(self, node: ast.For) -> None:
        self._enter_loop(node, frozenset(_target_names(node.target)))

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self._enter_loop(node, frozenset(_target_names(node.target)))

    def visit_While(self, node: ast.While) -> None:
        # No loop variable to reference; dynamic patterns keyed on mutated
        # locals are a documented v1 blind spot (heat lane must confirm).
        self._enter_loop(node)

    def check_complexity(self, node: ast.AST) -> None:
        for child in _iter_scope_nodes(node):
            if isinstance(child, _LOOP_NODES) and child is not node:
                key = (child.lineno, child.col_offset)
                if key in self._warned_loops:
                    continue
                self._warned_loops.add(key)
                self._plan.hints.append(AuditHint(
                    func_name=self._func_name,
                    lineno=child.lineno,
                    col=child.col_offset,
                    kind="nested_loop",
                    detail=(
                        f"nested '{type(child).__name__}' loop inside a loop "
                        f"in '{self._func_name}' -- O(N*M) scaling risk"
                    ),
                ))

    # -- attribute loads ------------------------------------------------------

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if (
            self._in_loop > 0
            and isinstance(node.value, ast.Name)
            and node.value.id in self._roots
        ):
            if isinstance(node.ctx, ast.Load):
                symbol = f"{node.value.id}.{node.attr}"
                self._plan.hints.append(AuditHint(
                    func_name=self._func_name,
                    lineno=node.lineno,
                    col=node.col_offset,
                    kind="attr_cache",
                    detail=(
                        f"cache '{symbol}' to a local "
                        f"before the loop in '{self._func_name}'"
                    ),
                    symbol=symbol,
                ))
            else:
                self._plan.skipped.append(AuditSkipped(
                    func_name=self._func_name,
                    lineno=node.lineno,
                    reason=(
                        f"'{node.value.id}.{node.attr}' is written, not read "
                        "-- caching does not apply"
                    ),
                ))
        self.generic_visit(node)

    # -- dynamic regex in loop (G2, advisory) --------------------------------

    def _visit_comp(self, node: ast.AST) -> None:
        names: set[str] = set()
        for gen in getattr(node, "generators", []):
            names.update(_target_names(gen.target))
        self._in_loop += 1
        self._loop_vars.append(names)
        self.generic_visit(node)
        self._loop_vars.pop()
        self._in_loop -= 1

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comp(node)

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comp(node)

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comp(node)

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comp(node)

    def visit_Call(self, node: ast.Call) -> None:
        method = None
        func = node.func
        # --- scan-site recording (double_scan detector, G2 follow-up) ---
        scan_text = None
        scan_kind = None
        if isinstance(func, ast.Name) and func.id in ("count_matches",
                                                      "uniq_samples") \
                and len(node.args) >= 2:
            scan_text, scan_kind = node.args[0], func.id
        elif isinstance(func, ast.Attribute) and func.attr in _RE_METHODS:
            # module-level re.<m>(pattern, ..., string): sub/subn carry the
            # string at index 2 (pattern, repl, string), the rest at 1.
            tidx = 2 if func.attr in ("sub", "subn") else 1
            if isinstance(func.value, ast.Name) \
                    and func.value.id in self._re_aliases and len(node.args) > tidx:
                scan_text, scan_kind = node.args[tidx], f"re.{func.attr}"
            elif isinstance(func.value, ast.Call) and node.args:
                scan_text, scan_kind = node.args[0], func.attr
        elif isinstance(func, ast.Name) and func.id in self._re_direct \
                and self._re_direct[func.id] in _RE_METHODS and len(node.args) >= 2:
            _dm = self._re_direct[func.id]
            _tidx = 2 if _dm in ("sub", "subn") else 1
            if len(node.args) > _tidx:
                scan_text, scan_kind = node.args[_tidx], f"re.{_dm}"
        if scan_text is not None and scan_kind is not None:
            key = ast.dump(scan_text)
            self._scan_sites.setdefault(key, []).append((node.lineno, scan_kind))
        # --- dynamic_regex_in_loop (existing) ---
        if self._in_loop > 0 and node.args:
            if (isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Name)
                    and func.value.id in self._re_aliases
                    and func.attr in _RE_METHODS):
                method = func.attr
            elif isinstance(func, ast.Name) and func.id in self._re_direct:
                method = self._re_direct[func.id]
            if method is not None:
                loop_vars = set().union(*self._loop_vars) if self._loop_vars else set()
                if loop_vars and _pattern_references(node.args[0], loop_vars):
                    self._plan.hints.append(AuditHint(
                        func_name=self._func_name,
                        lineno=node.lineno,
                        col=node.col_offset,
                        kind="dynamic_regex_in_loop",
                        detail=(
                            f"dynamic regex pattern built from a loop "
                            f"variable in '{self._func_name}' "
                            f"(re.{method} at line {node.lineno}) -- rebuilds "
                            f"and recompiles per iteration; build one pattern "
                            f"outside the loop (advisory, heat unverified)"
                        ),
                        symbol=f"re.{method}",
                    ))
        self.generic_visit(node)

    def finish(self) -> None:
        """Emit double_scan hints from recorded scan sites (per function).

        Fires when one text expression is scanned at >=3 sites, or when a
        count scan and a sample rescan share the same text (the measured
        fusion candidates). Advisory only -- fusion can also lose
        (measured -76% on merged-pattern overhead), so this never
        auto-rewrites; it tells a human/agent where to measure.
        """
        _Hint = AuditHint
        for sites in self._scan_sites.values():
            kinds = {k for _, k in sites}
            if len(sites) >= 3 or {"count_matches", "uniq_samples"} <= kinds:
                first_line = min(ln for ln, _ in sites)
                self._plan.hints.append(_Hint(
                    func_name=self._func_name,
                    lineno=first_line,
                    col=0,
                    kind="double_scan",
                    detail=(
                        f"multiple full-text regex scans over the same text "
                        f"in '{self._func_name}' ({len(sites)} sites: "
                        f"{', '.join(sorted(kinds))}) -- consider fusing "
                        f"into one pass deriving counts+samples together "
                        f"(advisory, measure first)"
                    ),
                    symbol=",".join(sorted(kinds)),
                ))


def analyze_tree(
    tree: ast.AST,
    filename: str = "<string>",
    cached_attr_roots: frozenset | set | None = None,
) -> AuditPlan:
    """Audit an already-parsed *tree* (P8: share one parse across detectors)."""
    roots = frozenset(cached_attr_roots) if cached_attr_roots else DEFAULT_CACHED_ATTR_ROOTS
    plan = AuditPlan()
    _func_nodes = _FUNC_NODES
    _auditor_cls = _FuncAuditor
    _collect = _collect_re_bindings
    _walk = ast.walk
    for node in _walk(tree):
        if isinstance(node, _func_nodes):
            aliases, direct = _collect(tree, node)
            auditor = _auditor_cls(node.name, roots, plan,
                                   re_aliases=aliases, re_direct=direct)
            auditor.generic_visit(node)
            auditor.finish()
    plan.hints.sort(key=lambda h: (h.func_name, h.lineno, h.col))
    return plan


def analyze_source(
    source: str,
    filename: str = "<string>",
    cached_attr_roots: frozenset | set | None = None,
) -> AuditPlan:
    """Analyze *source* text directly (no filesystem access) -- testable core."""
    tree = ast.parse(source, filename=filename)
    return analyze_tree(tree, filename=filename, cached_attr_roots=cached_attr_roots)


def analyze_file(
    file_path: str,
    cached_attr_roots: frozenset | set | None = None,
) -> AuditPlan:
    """Analyze the file at *file_path*. Raises OSError/SyntaxError like siblings."""
    source = Path(file_path).read_text(encoding="utf-8")
    return analyze_source(source, filename=file_path, cached_attr_roots=cached_attr_roots)


def main(argv: list[str] | None = None) -> None:
    """CLI: audit files, print hints, exit 0/1/2 per the gate contract.

    Default is advisory (exit 0 even with hints -- pre-commit fail-open);
    ``--strict`` exits 1 when any hint is found. Unreadable/unparseable
    files are harness errors (exit 2), never silent passes. ``--json``
    emits hints with fingerprints for CI diffing.
    """
    parser = argparse.ArgumentParser(
        description="Static AST performance audit (nested loops, in-loop global loads).",
    )
    parser.add_argument(
        "--files", nargs="+", required=True, help="Python files to audit.",
    )
    parser.add_argument(
        "--strict", action="store_true",
        help="Exit 1 when any hint is found (default: advisory, exit 0).",
    )
    parser.add_argument(
        "--json", action="store_true", help="Emit hints as JSON instead of text.",
    )
    args = parser.parse_args(argv)

    plans: dict[str, AuditPlan] = {}
    harness_errors: list[str] = []
    for path in args.files:
        try:
            plans[path] = analyze_file(path)
        except (OSError, SyntaxError, UnicodeDecodeError) as exc:
            harness_errors.append(f"{path}: cannot audit ({exc})")

    if args.json:
        print(json.dumps([
            {
                "file": path, "function": h.func_name, "line": h.lineno,
                "check": h.kind, "detail": h.detail,
                "fingerprint": h.fingerprint,
            }
            for path, plan in plans.items()
            for h in plan.hints
        ], indent=2))
    else:
        for path, plan in plans.items():
            for h in plan.hints:
                print(f"[WARN] {path}:{h.lineno}: {h.detail}")
            for s in plan.skipped:
                print(f"[SKIP] {path}:{s.lineno}: {s.reason}")

    for err in harness_errors:
        print(f"Error: {err}", file=sys.stderr)

    if harness_errors:
        sys.exit(2)
    if args.strict and any(plan.hints for plan in plans.values()):
        sys.exit(1)


if __name__ == "__main__":
    main()
