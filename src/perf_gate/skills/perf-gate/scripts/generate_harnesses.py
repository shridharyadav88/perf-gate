"""Generate saved input harnesses for functions the probe search cannot call.

One-time, opt-in, budget-capped generation (plan increments 1b/3):
for each selected target, try in order

1. **Mined conversion** (deterministic, zero-token): real call sites
   from ``mine_callsites`` become a Tier-A builder (plain-literal args)
   or a Tier-B spec (constructor/path args), with the size element
   marked as the scale point.
2. **LLM proposal** (existing `llm_harness` lane): Tier-A code via
   `propose_and_validate`; Tier-B spec JSON via a schema prompt,
   validated by materialization smoke.

Validated builders/specs are written under
``<repo>/.perf-gate/harnesses/`` (hash-named files + `manifest.json`)
for zero-token replay by `generate_baseline_csv.py`. Cmd-shaped
targets are deferred in v1 (`skipped: cmd-deferred`). Generation
never runs inside a scan; replay trust/approval gates live in
`harness_store`.
"""

from __future__ import annotations

import argparse
import ast
import csv
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness_store  # noqa: E402
import llm_harness  # noqa: E402
import mine_callsites  # noqa: E402
from profilers import run_big_o  # noqa: E402

_TIERB_SHAPES = frozenset({"object", "unannotated", "path-only", "path+other"})

_PLAIN_ANNS = frozenset({
    "str", "int", "float", "bool", "bytes", "list", "dict", "set", "tuple",
})
_PATH_NAMES = frozenset({
    "file", "filename", "filepath", "pathname", "dir", "dirname",
    "directory", "path", "file_path", "input_file", "output_file",
})


def classify_shape(func_node) -> str:
    """Signature-shape class (plan §1 method): zero-arg / cmd / path-only
    / path+other / object / unannotated / plain."""
    _plain_anns = _PLAIN_ANNS
    _path_names = _PATH_NAMES
    params = func_node.args.args
    if not params:
        return "zero-arg"
    names = [p.arg for p in params]

    def _ann(p) -> str:
        try:
            return ast.unparse(p.annotation) if p.annotation else ""
        except Exception:
            return ""

    def _is_path(nm: str) -> bool:
        low = nm.lower()
        return low in _path_names or "path" in low

    if any(nm in ("cmd", "command") for nm in names):
        return "cmd"
    if all(_is_path(nm) for nm in names):
        return "path-only"
    if any(_is_path(nm) for nm in names):
        return "path+other"
    anns = {p.arg: _ann(p) for p in params}
    for nm in names:
        a = anns[nm]
        if a and a not in _plain_anns and not a.startswith(
                ("list[", "dict[", "set[", "tuple[", "str |", "int |")):
            return "object"
    if any(not anns[nm] for nm in names):
        return "unannotated"
    return "plain"


def _literal(expr: ast.expr):
    return ast.literal_eval(expr)


def _scaled_expr(value_src: str, value) -> str:
    """Builder expression scaling a literal first element with n."""
    if isinstance(value, list):
        first = value[0] if value else 0
        return f"[{first!r}] * n"
    if isinstance(value, str):
        return f"{(value[:1] or 'x')!r} * n"
    if isinstance(value, dict):
        return "{i: None for i in range(n)}"
    if isinstance(value, int) and not isinstance(value, bool):
        return "n"
    return value_src


def _caller_assignments(tree, lineno: int) -> dict:
    """Simple `name = expr` assignments visible at *lineno* (last wins)."""
    _ast = ast
    scopes = [n for n in _ast.walk(tree)
              if isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef))
              and n.lineno <= lineno <= (n.end_lineno or n.lineno)]
    scopes.sort(key=lambda n: n.lineno)
    scope = scopes[-1] if scopes else None
    assigns: dict[str, object] = {}
    ordered = []

    def _collect_from(node):
        for sub in _ast.walk(node):
            if isinstance(sub, (_ast.Assign, _ast.AnnAssign)) \
                    and sub.lineno < lineno:
                ordered.append(sub)

    _collect_from(tree)
    if scope is not None:
        _collect_from(scope)
    ordered.sort(key=lambda s: s.lineno)
    _apply_assigns(ordered, assigns, _ast)
    return assigns


def _apply_one(stmt, assigns: dict, _ast) -> None:
    targets = stmt.targets if isinstance(stmt, _ast.Assign) else [stmt.target]
    for tgt in targets:
        if isinstance(tgt, _ast.Name) and getattr(stmt, "value", None) is not None:
            assigns[tgt.id] = stmt.value


def _apply_assigns(ordered: list, assigns: dict, _ast) -> None:
    _one = _apply_one
    for stmt in ordered:
        _one(stmt, assigns, _ast)


def _resolve_expr(expr, assigns: dict, depth: int = 0):
    """Substitute caller-local names with their assigned expressions."""
    _ast = ast
    if depth > 3:
        return expr
    if isinstance(expr, _ast.Name) and expr.id in assigns:
        return _resolve_expr(assigns[expr.id], assigns, depth + 1)
    if isinstance(expr, _ast.Call):
        expr = _ast.Call(
            func=_resolve_expr(expr.func, assigns, depth + 1),
            args=[_resolve_expr(a, assigns, depth + 1) for a in expr.args],
            keywords=[_ast.keyword(arg=kw.arg,
                                   value=_resolve_expr(kw.value, assigns,
                                                        depth + 1))
                      for kw in expr.keywords])
        return _ast.copy_location(expr, expr)
    if isinstance(expr, (_ast.List, _ast.Tuple, _ast.Set)):
        rebuilt = type(expr)(elts=[_resolve_expr(e, assigns, depth + 1)
                                   for e in expr.elts], ctx=_ast.Load())
        return _ast.copy_location(rebuilt, expr)
    if isinstance(expr, _ast.Dict):
        rebuilt = _ast.Dict(
            keys=[_resolve_expr(k, assigns, depth + 1) if k else None
                  for k in expr.keys],
            values=[_resolve_expr(v, assigns, depth + 1)
                    for v in expr.values])
        return _ast.copy_location(rebuilt, expr)
    return expr


def resolved_site_args(site_file: str, site_lineno: int,
                       arg_sources: list[str]) -> list[str]:
    """Arg sources with caller-local names substituted by assignments.

    Real call sites pass variables (`_filter_plan(tier, plan, fn)`),
    not literals — substitution turns `plan` back into its
    construction (`Plan(safe=[...])`) when the caller assigned it
    locally. Unresolvable names pass through (conversion then fails
    safe to the LLM lane).
    """
    try:
        tree = ast.parse(Path(site_file).read_text())
    except Exception:
        return arg_sources
    assigns = _caller_assignments(tree, site_lineno)
    if not assigns:
        return arg_sources
    out = []
    _parse = ast.parse
    _unparse = ast.unparse
    _resolve = _resolve_expr
    for src in arg_sources:
        try:
            expr = _parse(src, mode="eval").body
            out.append(_unparse(_resolve(expr, assigns)))
        except Exception:
            out.append(src)
    return out


def _tierA_from_site(site_args: list[str]) -> str | None:
    """Mined literal args -> build_input source, or None if unconvertible."""
    _lit = _literal
    _scaled = _scaled_expr
    _ast = ast
    exprs = []
    scaled_one = False
    for src in site_args:
        try:
            tree = _ast.parse(src, mode="eval")
            value = _lit(tree.body)
        except Exception:
            return None
        if not scaled_one and isinstance(value, (list, str, dict)):
            exprs.append(_scaled(src, value))
            scaled_one = True
        elif not scaled_one and isinstance(value, int) \
                and not isinstance(value, bool):
            exprs.append("n")
            scaled_one = True
        else:
            exprs.append(src)
    if not scaled_one:
        return None
    joined = ", ".join(exprs)
    return f"def build_input(n):\n    return (({joined},), {{}})\n"


def _plain_node(value, scale: bool) -> dict:
    node = {"type": "plain", "value": value}
    if scale:
        node["scale"] = True
    return node


def _node_from_expr(expr, scale_state: dict, target_module):
    """Mined arg expression -> Tier-B spec node (or raise ValueError)."""
    import dataclasses

    _rec = _node_from_expr
    _lit = _literal
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
        cls = getattr(target_module, expr.func.id, None)
        if isinstance(cls, type) and dataclasses.is_dataclass(cls) \
                and getattr(cls, "__module__", None) == target_module.__name__:
            field_names = [f.name for f in dataclasses.fields(cls)]
            fields = {}
            for i, sub in enumerate(expr.args):
                if i >= len(field_names):
                    raise ValueError("too many positional fields")
                fields[field_names[i]] = _rec(
                    sub, scale_state, target_module)
            for kw in expr.keywords:
                if kw.arg is None:
                    raise ValueError("**kwargs in constructor")
                fields[kw.arg] = _rec(kw.value, scale_state,
                                      target_module)
            return {"type": "object", "class": expr.func.id,
                    "fields": fields}
        raise ValueError(f"call to {expr.func.id!r} not a local dataclass")
    value = _lit(expr)
    if not scale_state["scaled"] and isinstance(value, (list, str, dict)):
        scale_state["scaled"] = True
        return _plain_node(value, True)
    return _plain_node(value, False)


def _tierB_from_site(site_args: list[str], param_names: list[str],
                     shape: str, target_module) -> dict | None:
    """Mined args -> Tier-B spec, or None if unconvertible."""
    _pnames = _PATH_NAMES
    _lit = _literal
    _node = _node_from_expr
    _ast = ast
    if len(site_args) != len(param_names):
        return None
    nodes = []
    scale_state = {"scaled": False}
    for src, pname in zip(site_args, param_names):
        try:
            expr = _ast.parse(src, mode="eval").body
        except SyntaxError:
            return None
        if shape in ("path-only", "path+other") and (
                "path" in pname.lower() or pname.lower() in _pnames):
            try:
                text = _lit(expr)
            except Exception:
                return None
            if not isinstance(text, str):
                return None
            nodes.append({"type": "path", "suffix": ".txt",
                          "lines": "scale", "text": text.splitlines()[0]
                          if text.splitlines() else "x"})
            scale_state["scaled"] = True
            continue
        try:
            nodes.append(_node(expr, scale_state, target_module))
        except Exception:
            return None
    if not scale_state["scaled"] and shape not in ("path-only",):
        # Object specs may scale via a nested field (already marked);
        # anything else without a scale point cannot grow.
        if not any(_has_scale(n) for n in nodes):
            return None
    return {"args": nodes, "kwargs": {}}


def _has_scale(node) -> bool:
    if isinstance(node, dict):
        if node.get("scale"):
            return True
        if node.get("type") == "path":
            return True
        return any(_has_scale(v) for v in node.get("fields", {}).values())
    return False


def _smoke_target(target_func, adapter) -> None:
    """Execute the target at two smoke sizes under the offline guard."""
    with harness_store.offline_guard():
        adapter([0] * 8)
        adapter([0] * 64)


def _generation_smoke_tierA(code: str, target_module, target_func) -> None:
    build_fn = llm_harness.validate_build_input(code, None)
    adapter = llm_harness.bind_adapter(build_fn, target_func)
    _smoke_target(target_func, adapter)


def _generation_smoke_tierB(spec: dict, target_module, target_func) -> None:
    build = harness_store.tierb_build_fn(spec, target_module)
    harness_store.tierb_smoke(build)
    _rm = harness_store._rmtree

    def _adapter(data, _build=build, _target=target_func):
        args, kwargs, cleanups, _sized = _build(len(data))
        try:
            return _target(*args, **kwargs)
        finally:
            for path in cleanups:
                _rm(path)

    _smoke_target(target_func, _adapter)


SPEC_PROMPT_HINT = (
    "Return ONLY a JSON object with schema_version 1 shape: "
    "{\"args\": [<node>...], \"kwargs\": {<name>: <node>}} where node is "
    "{\"type\":\"plain\",\"value\":<json>,\"scale\":bool} | "
    "{\"type\":\"object\",\"class\":\"<NameDefinedInTargetModule>\","
    "\"fields\":{<k>:<node>}} | "
    "{\"type\":\"ast\",\"ast_class\":\"FunctionDef\",\"body_count\":\"scale\"} | "
    "{\"type\":\"path\",\"suffix\":\".txt\",\"lines\":\"scale\",\"text\":\"...\"}. "
    "Exactly one node carries the scale marker."
)


def _try_obj_at(text: str, start: int, _loads):
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                try:
                    obj = _loads(text[start:i + 1])
                except ValueError:
                    return None
                return obj if isinstance(obj, dict) else None
    return None


def _extract_json(text: str) -> dict | None:
    _loads = json.loads
    _try = _try_obj_at
    start = text.find("{")
    while start >= 0:
        obj = _try(text, start, _loads)
        if obj is not None:
            return obj
        start = text.find("{", start + 1)
    return None


def _sidecar_rows(path: str, _loads, _Path) -> list:
    try:
        doc = _loads(_Path(path).read_text())
    except Exception:
        return []
    rows = doc.get("rows", []) if isinstance(doc, dict) else []
    return rows if isinstance(rows, list) else []


def _count_sidecar(rows: list, streaks: dict, done: set) -> None:
    seen_this: set[str] = set()
    for row in rows:
        key = f"{row.get('file')}::{row.get('function')}"
        if key in seen_this or key in done:
            continue
        seen_this.add(key)
        if row.get("harness_refused") == "bad-fit":
            streaks[key] = streaks.get(key, 0) + 1
        else:
            done.add(key)


def _refusal_counts(sidecar_paths: list[str]) -> dict:
    """Consecutive newest-first bad-fit refusal counts per target key.

    Sidecars arrive newest-first; a key's streak ends at its first
    non-bad-fit recorded scan. Duplicate rows within one sidecar
    count once.
    """
    _loads = json.loads
    _Path = Path
    _rows_of = _sidecar_rows
    _count = _count_sidecar
    streaks: dict[str, int] = {}
    done: set[str] = set()
    for path in sidecar_paths:
        _count(_rows_of(path, _loads, _Path), streaks, done)
    return streaks


def _pick_ollama_model(names: list[str]) -> str:
    """Choose an installed Ollama model: the shipped default if present,
    else the first coder/qwen non-embedding model, else the default."""
    _default = llm_harness.default_model("ollama")
    if _default in names:
        return _default
    _embed_tokens = ("embed", "bge", "nomic")
    for name in names:
        low = name.lower()
        if any(tok in low for tok in _embed_tokens):
            continue
        if "coder" in low or "qwen" in low:
            return name
    for name in names:
        if not any(tok in name.lower() for tok in _embed_tokens):
            return name
    return _default


_RESOLVED_MODEL: dict = {}


def _resolve_model(backend: str, model) -> str:
    """Explicit model wins; Ollama resolves against installed models
    (a wrong default name 404s every call)."""
    if model:
        return model
    if backend != "ollama":
        return llm_harness.default_model(backend)
    if "ollama" in _RESOLVED_MODEL:
        return _RESOLVED_MODEL["ollama"]
    resolved = llm_harness.default_model("ollama")
    try:
        import urllib.request

        with urllib.request.urlopen(
                f"{llm_harness.ollama_host()}/api/tags", timeout=5) as resp:
            tags = json.loads(resp.read())
        names = [m.get("name", "") for m in tags.get("models", [])]
        resolved = _pick_ollama_model(names)
    except Exception:
        pass
    _RESOLVED_MODEL["ollama"] = resolved
    return resolved


def _probe_errors(target_func) -> str:
    """Deterministic probe-search failures, fed to the LLM prompt."""
    _build = run_big_o._build_adapter
    errs = []
    for cand, desc in _build(target_func):
        try:
            cand([0, 1, 2, 3, 4])
        except Exception as exc:
            errs.append(f"{desc}: {type(exc).__name__}: {str(exc)[:100]}")
        if len(errs) >= 4:
            break
    return "; ".join(errs)


def _llm_tierA(file_path: str, func_name: str, target_func, backend: str,
               model, timeout: float) -> dict:
    """propose_and_validate with error-feedback + backend retries."""
    _lh = llm_harness
    _propose = _lh.propose_and_validate
    _Needs = _lh.LlmNeedsResource
    _PropErr = _lh.LlmProposalError
    _Backend = _lh.LlmBackendUnreachable
    _sleep = time.sleep
    feedback = _probe_errors(target_func)
    last_exc = None
    proposal_retried = False
    backend_retries = 0
    while True:
        try:
            return _propose(file_path, func_name, feedback, backend=backend,
                            model=model, timeout=timeout, cache={},
                            cache_path=None)
        except _Needs:
            raise
        except _Backend as exc:
            backend_retries += 1
            if backend_retries > 3:
                raise
            _sleep(2.0 * backend_retries)
        except _PropErr as exc:
            if proposal_retried:
                raise
            proposal_retried = True
            last_exc = exc
            feedback = f"{feedback}; previous proposal rejected: {exc}"


def _collect_examples(path, wanted: set, classes: dict, _parse, _unparse,
                      _ast_mod) -> None:
    try:
        tree = _parse(Path(path).read_text())
    except Exception:
        return
    for node in _ast_mod.walk(tree):
        if isinstance(node, _ast_mod.Call) \
                and isinstance(node.func, _ast_mod.Name) \
                and node.func.id in wanted:
            examples = classes[node.func.id]["examples"]
            if len(examples) < 2:
                examples.append(_unparse(node)[:200])


def _constructor_evidence(repo: str, target_module) -> dict:
    """Dataclasses defined in the target module + real constructions.

    Returns {class_name: {"fields": [...], "examples": [<src>, ...]}} —
    fed into Tier-B prompts so the model names real classes/fields
    instead of guessing.
    """
    import dataclasses

    _walk_files = mine_callsites._iter_repo_files
    _parse = ast.parse
    _unparse = ast.unparse
    _ast_mod = ast
    _collect = _collect_examples
    classes: dict[str, dict] = {}
    for name in dir(target_module):
        obj = getattr(target_module, name, None)
        if isinstance(obj, type) and dataclasses.is_dataclass(obj) \
                and getattr(obj, "__module__", None) == target_module.__name__:
            classes[name] = {"fields": [f.name for f in
                                        dataclasses.fields(obj)],
                             "examples": []}
    if not classes:
        return classes
    wanted = set(classes)
    for path in _walk_files(repo):
        _collect(path, wanted, classes, _parse, _unparse, _ast_mod)
    return classes


def _evidence_block(evidence: dict) -> str:
    if not evidence:
        return ""
    lines = ["Classes defined in the target module (use these names):"]
    for name, info in sorted(evidence.items()):
        lines.append(f"- {name}: fields={info['fields']} "
                     f"examples={info['examples']}")
    return "\n".join(lines) + "\n"


def _mine_convert(sites, shape: str, param_names: list[str], module,
                  target_func):
    """First mined site that converts + passes smoke -> (payload, kind)."""
    _tA = _tierA_from_site
    _tB = _tierB_from_site
    _smokeA = _generation_smoke_tierA
    _smokeB = _generation_smoke_tierB
    _dumps = json.dumps
    _tierb_shapes = _TIERB_SHAPES
    _resolve_args = resolved_site_args
    for site in sites:
        site_args = _resolve_args(site.file, site.lineno, site.args)
        code = _tA(site_args)
        if code is not None:
            try:
                _smokeA(code, module, target_func)
                return code.encode(), "tierA"
            except Exception:
                pass
        if shape in _tierb_shapes:
            try:
                spec = _tB(site_args, param_names, shape, module)
                if spec is None:
                    continue
                _smokeB(spec, module, target_func)
                return _dumps(spec).encode(), "tierB"
            except Exception:
                continue
    return None, ""


def _call_with_backend_retry(_gen_text, _Backend, _sleep, backend,
                             resolved_model, prompt, timeout,
                             max_tokens) -> str:
    retries = 0
    while True:
        try:
            return _gen_text(backend, resolved_model, prompt, timeout,
                             max_tokens)
        except _Backend:
            retries += 1
            if retries > 3:
                raise
            _sleep(2.0 * retries)


def _llm_tierB(repo: str, file_path: str, func_name: str, module,
               target_func, backend: str, resolved_model: str,
               timeout: float) -> tuple[bytes, str]:
    """LLM Tier-B spec generation with one smoke-feedback retry."""
    _lh = llm_harness
    _extract = _extract_json
    _smokeB = _generation_smoke_tierB
    func_src, sig_desc = _lh.extract_function_source(file_path, func_name)
    evidence = _evidence_block(_constructor_evidence(repo, module))
    prompt = (f"Function:\n{func_src}\nSignature: {sig_desc}\n"
              + evidence + SPEC_PROMPT_HINT)
    _Backend = _lh.LlmBackendUnreachable
    _sleep = time.sleep
    _call = _call_with_backend_retry
    last_err = None
    spec = None
    for _attempt in range(2):
        text = _call(_lh.generate_text, _Backend, _sleep, backend,
                     resolved_model, prompt, timeout,
                     _lh.DEFAULT_MAX_TOKENS)
        spec = _extract(text)
        if spec is None:
            last_err = ValueError("no spec JSON in model reply")
            prompt += "\nPrevious reply had no valid JSON spec."
            continue
        try:
            _smokeB(spec, module, target_func)
            break
        except Exception as exc:
            last_err = exc
            prompt += f"\nPrevious spec rejected: {exc}"
    else:
        raise last_err if last_err else ValueError("spec failed")
    return json.dumps(spec).encode(), hashlib.sha256(
        prompt.encode()).hexdigest()


def generate_for_target(repo: str, file_path: str, func_name: str,
                        harness_dir: Path, backend: str, model,
                        timeout: float, approve: bool, budget: dict,
                        refusal_counts: dict) -> dict:
    """Generate (or skip) one harness; return a report record."""
    record = {"file": file_path, "function": func_name, "status": "",
              "kind": "", "provenance": ""}
    key = harness_store.entry_key(Path(repo), file_path, func_name)
    if refusal_counts.get(f"{file_path}::{func_name}", 0) >= 2:
        record["status"] = "skipped: disabled-after-refusals"
        return record
    tree = ast.parse(Path(file_path).read_text())
    func_node = next((n for n in tree.body
                      if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                      and n.name == func_name), None)
    if func_node is None:
        record["status"] = "skipped: not-found"
        return record
    shape = classify_shape(func_node)
    if shape == "cmd":
        record["status"] = "skipped: cmd-deferred"
        return record
    if shape == "zero-arg":
        record["status"] = "skipped: zero-arg"
        return record
    module = run_big_o.load_module(file_path)
    target_func = getattr(module, func_name)
    param_names = [p.arg for p in func_node.args.args]
    _signature, sites = mine_callsites.mine(repo, file_path, func_name)

    payload: bytes | None = None
    kind = ""
    provenance = ""
    model_used = ""
    prompt_sha = ""
    # 1) Mined conversion. Tier-A conversion is always tried first --
    # the generation smoke executes the real target, so a shape
    # mismatch simply falls through to Tier-B conversion.
    _mine = _mine_convert
    _mined_payload, _mined_kind = _mine(sites, shape, param_names, module,
                                        target_func)
    if _mined_payload is not None:
        payload, kind, provenance = _mined_payload, _mined_kind, "mined"
    # 2) LLM fallback (budget-gated).
    if payload is None and budget.get("remaining", 0) > 0:
        budget["remaining"] -= 1
        resolved_model = _resolve_model(backend, model)
        _tierb_shapes = _TIERB_SHAPES
        _llmB = _llm_tierB
        try:
            if shape in _tierb_shapes:
                payload, prompt_sha = _llmB(
                    repo, file_path, func_name, module, target_func,
                    backend, resolved_model, timeout)
                kind, provenance = "tierB", "llm"
                model_used = resolved_model
            else:
                outcome = _llm_tierA(file_path, func_name, target_func,
                                     backend, resolved_model, timeout)
                payload = outcome["code"].encode()
                kind, provenance = "tierA", "llm"
                model_used = outcome.get("model", "") or resolved_model
                prompt_sha = outcome.get("prompt_sha", "")
        except llm_harness.LlmNeedsResource as exc:
            record["status"] = f"needs-resource: {str(exc)[:120]}"
            return record
        except Exception as exc:
            record["status"] = f"llm-failed: {type(exc).__name__}: {str(exc)[:120]}"
            return record
    if payload is None:
        record["status"] = "skipped: no-convertible-template"
        return record
    suffix = ".py" if kind == "tierA" else ".json"
    rel = harness_store.entry_key(Path(repo), file_path, func_name)
    builder_name = harness_store.builder_filename(rel, func_name, suffix)
    builders_dir = harness_dir / "builders"
    builders_dir.mkdir(parents=True, exist_ok=True)
    (builders_dir / builder_name).write_bytes(payload)
    entry = {
        "kind": kind,
        "builder": f"builders/{builder_name}",
        "sha256": hashlib.sha256(payload).hexdigest(),
        "signature_sha256": harness_store.signature_fingerprint(
            file_path, func_name),
        "provenance": provenance,
        "model": model_used,
        "prompt_sha": prompt_sha,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "validator_version": harness_store.SCHEMA_VERSION,
    }
    if kind == "tierB":
        entry["approved"] = bool(approve)
    manifest_path = harness_dir / harness_store.MANIFEST_NAME
    doc = {"schema_version": harness_store.SCHEMA_VERSION, "entries": {}}
    if manifest_path.is_file():
        try:
            doc = json.loads(manifest_path.read_text())
        except ValueError:
            pass
    doc.setdefault("entries", {})[key] = entry
    harness_dir.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(doc, indent=1, sort_keys=True))
    record.update({"status": "generated", "kind": kind,
                   "provenance": provenance})
    return record


def _both_failed_targets(csv_path: str) -> list[tuple[str, str]]:
    rows = list(csv.DictReader(
        [l for l in Path(csv_path).read_text().splitlines()
         if not l.startswith("#")]))
    measured = lambda r: (r.get("big_o_error") or "").strip() \
        and (r.get("line_profile_error") or "").strip()
    return [(r["file"], r["function"]) for r in rows if measured(r)]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Generate saved input harnesses (mined-first, LLM "
                    "fallback) into <repo>/.perf-gate/harnesses/.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--from-baseline", default=None,
                        help="Classified baseline CSV; targets are its "
                        "both-lane-failed rows.")
    parser.add_argument("--target", action="append", default=[],
                        metavar="FILE::FUNC",
                        help="Explicit target (repeatable).")
    parser.add_argument("--harness-dir", default=None)
    parser.add_argument("--backend", choices=["ollama", "openrouter", "meta"],
                        default="ollama")
    parser.add_argument("--model", default=None)
    parser.add_argument("--llm-budget", type=int, default=20,
                        help="Max LLM calls this run (default: 20).")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--approve", action="store_true",
                        help="Mark Tier-B entries approved:true.")
    parser.add_argument("--refusals", action="append", default=[],
                        metavar="SIDECAR",
                        help="Scan .inputs.json sidecar (repeatable, "
                        "newest first) for bad-fit auto-disable.")
    parser.add_argument("--limit", type=int, default=0,
                        help="process at most N targets (0 = all); "
                        "combine with --offset for resumable chunks")
    parser.add_argument("--offset", type=int, default=0,
                        help="skip the first N targets")
    args = parser.parse_args(argv)

    targets: list[tuple[str, str]] = []
    if args.from_baseline:
        targets.extend(_both_failed_targets(args.from_baseline))
    for spec in args.target:
        f, _, fn = spec.partition("::")
        targets.append((f, fn))
    if not targets:
        parser.error("no targets: pass --from-baseline or --target")
    if args.offset:
        targets = targets[args.offset:]
    if args.limit:
        targets = targets[:args.limit]
    harness_dir = Path(args.harness_dir) if args.harness_dir else (
        Path(args.repo) / harness_store.HARNESS_DIRNAME)
    _existing = set()
    _manifest_path = harness_dir / harness_store.MANIFEST_NAME
    if _manifest_path.is_file():
        try:
            _existing = set(json.loads(
                _manifest_path.read_text()).get("entries", {}))
        except ValueError:
            _existing = set()
    counts = _refusal_counts(args.refusals)
    budget = {"remaining": args.llm_budget}
    generated = skipped = 0
    _gen_one = generate_for_target
    _entry_key = harness_store.entry_key
    _repo_path = Path(args.repo)
    for file_path, func_name in targets:
        if _entry_key(_repo_path, file_path, func_name) in _existing:
            print(f"skipped: already-harnessed: {file_path}::{func_name} ()")
            skipped += 1
            continue
        rec = _gen_one(
            args.repo, file_path, func_name, harness_dir, args.backend,
            args.model, args.timeout, args.approve, budget, counts)
        print(f"{rec['status']}: {file_path}::{func_name} "
              f"({rec['kind']} {rec['provenance']})")
        if rec["status"] == "generated":
            generated += 1
        else:
            skipped += 1
    print(f"generated={generated} skipped={skipped} "
          f"llm_spent={args.llm_budget - budget['remaining']}")


if __name__ == "__main__":
    main()
