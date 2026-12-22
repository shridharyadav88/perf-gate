"""Saved input harnesses: manifest verification + replay adapters.

A target repo may commit ``.perf-gate/harnesses/`` — a shared
``manifest.json`` (schema_version 1, keyed by ``<relpath>::<function>``)
plus flat, hash-named builder files — so functions whose inputs the
deterministic probe search cannot synthesize (dataclass objects, AST
nodes, file paths) can still be measured, at zero token cost, on
every run. Generation lives in ``generate_harnesses.py``; this module
is replay-only plus the shared verification/materialization rules.

Trust model (plan §3.3/3.4): replay requires an explicit trust gate
(``--trust-harnesses`` / ``PERF_GATE_TRUST_HARNESSES=1``) for both
tiers; Tier B additionally requires ``approved: true`` per entry.
Every entry is hash- and signature-verified before use; any mismatch
refuses fail-closed to the probe search. Tier-A builders exec in the
safe-builtins namespace (`llm_harness`); Tier-B specs are data
materialized under strict rules (classes defined in the target
module, dataclass/Enum only, plus stdlib ``ast`` built here; path
content only under a temp dir cleaned up after the measured call).
"""

from __future__ import annotations

import ast as _ast
import contextlib
import hashlib
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import llm_harness  # noqa: E402

SCHEMA_VERSION = 1
HARNESS_DIRNAME = Path(".perf-gate") / "harnesses"
MANIFEST_NAME = "manifest.json"
TRUST_ENV = "PERF_GATE_TRUST_HARNESSES"
OFFLINE_ENV = "PERF_GATE_HARNESS_OFFLINE"


class HarnessRefused(Exception):
    """A harness entry exists but must not be used (reason recorded)."""


def signature_fingerprint(file_path: str, func_name: str) -> str:
    """sha256 over function source + signature description."""
    source, desc = llm_harness.extract_function_source(file_path, func_name)
    return hashlib.sha256(f"{source}|{desc}".encode()).hexdigest()


def builder_filename(file_path: str, func_name: str, suffix: str) -> str:
    digest = hashlib.sha256(f"{file_path}::{func_name}".encode()).hexdigest()
    return f"{digest[:16]}{suffix}"


def discover(file_path: str) -> Path | None:
    """Nearest ancestor of *file_path* holding the harness manifest."""
    cur = Path(file_path).absolute().parent
    _name = MANIFEST_NAME
    _dir = HARNESS_DIRNAME
    while True:
        cand = cur / _dir / _name
        if cand.is_file():
            return cand.parent
        if cur == cur.parent:
            return None
        cur = cur.parent


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_manifest(harness_dir: Path):
    """Return (manifest_dict, manifest_sha256); raise HarnessRefused."""
    path = harness_dir / MANIFEST_NAME
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise HarnessRefused(f"manifest-unreadable: {exc}") from exc
    try:
        doc = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise HarnessRefused(f"manifest-malformed: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("schema_version") != SCHEMA_VERSION:
        raise HarnessRefused(
            f"manifest-schema: schema_version={doc.get('schema_version')!r} "
            f"!= {SCHEMA_VERSION}")
    if not isinstance(doc.get("entries"), dict):
        raise HarnessRefused("manifest-schema: entries must be an object")
    return doc, _sha256(raw)


def entry_key(repo_root: Path, file_path: str, func_name: str) -> str:
    rel = os.path.relpath(os.path.abspath(file_path), repo_root)
    return f"{rel}::{func_name}"


def repo_root_of(harness_dir: Path) -> Path:
    """`<repo>/.perf-gate/harnesses` -> `<repo>`."""
    return harness_dir.parent.parent


def is_trusted(flag: bool) -> bool:
    return bool(flag) or os.environ.get(TRUST_ENV) == "1"


@contextlib.contextmanager
def offline_guard():
    """Block socket connects during builder/materialization work."""
    if os.environ.get(OFFLINE_ENV) != "1":
        yield
        return
    import socket

    _real_connect = socket.socket.connect
    _real_connect_ex = socket.socket.connect_ex

    def _blocked(self, *a, **kw):
        raise OSError("harness offline guard: network disabled")

    socket.socket.connect = _blocked  # type: ignore[assignment]
    socket.socket.connect_ex = _blocked  # type: ignore[assignment]
    try:
        yield
    finally:
        socket.socket.connect = _real_connect  # type: ignore[assignment]
        socket.socket.connect_ex = _real_connect_ex  # type: ignore[assignment]


def _check_entry(entry, harness_dir: Path, file_path: str, func_name: str):
    """Verify one manifest entry; return (builder_bytes, kind)."""
    if entry.get("disabled"):
        raise HarnessRefused("disabled")
    kind = entry.get("kind")
    if kind not in ("tierA", "tierB"):
        raise HarnessRefused(f"schema: bad kind {kind!r}")
    if kind == "tierB" and not entry.get("approved"):
        raise HarnessRefused("unapproved-tierB")
    builder_rel = entry.get("builder")
    if not isinstance(builder_rel, str) or not builder_rel:
        raise HarnessRefused("schema: missing builder path")
    builder_path = (harness_dir / builder_rel).resolve()
    try:
        builder_path.relative_to(harness_dir.resolve())
    except ValueError:
        raise HarnessRefused("schema: builder escapes harness dir") from None
    try:
        raw = builder_path.read_bytes()
    except OSError as exc:
        raise HarnessRefused(f"builder-unreadable: {exc}") from exc
    if _sha256(raw) != entry.get("sha256"):
        raise HarnessRefused("hash-mismatch")
    try:
        fp = signature_fingerprint(file_path, func_name)
    except Exception as exc:
        raise HarnessRefused(f"fingerprint-unavailable: {exc}") from exc
    if fp != entry.get("signature_sha256"):
        raise HarnessRefused("stale-signature")
    return raw, kind


def _scale_plain(value, n: int):
    """Scaled plain value: the size axis for Tier-B plain nodes."""
    if isinstance(value, list):
        return [value[0] if value else 0] * n
    if isinstance(value, str):
        return (value[:1] or "x") * n
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return n
    if isinstance(value, dict):
        return {i: None for i in range(n)}
    return value


def _materialize_node(node, n: int, target_module, cleanups: list):
    """Materialize one spec node -> (value, sized_contribution)."""
    import dataclasses
    import enum

    _mat = _materialize_node
    if not isinstance(node, dict):
        return node, 0
    ntype = node.get("type")
    if ntype == "plain":
        value = node.get("value")
        if node.get("scale"):
            scaled = _scale_plain(value, n)
            contrib = len(scaled) if hasattr(scaled, "__len__") else 0
            return scaled, contrib
        return value, 0
    if ntype == "object":
        cls_name = str(node.get("class", "")).rsplit(".", 1)[-1]
        cls = getattr(target_module, cls_name, None)
        if cls is None or not isinstance(cls, type):
            raise HarnessRefused(f"object: {cls_name!r} not in target module")
        if getattr(cls, "__module__", None) != target_module.__name__:
            raise HarnessRefused(
                f"object: {cls_name!r} not defined in target module")
        if issubclass(cls, enum.Enum):
            members = list(cls)
            if not members:
                raise HarnessRefused(f"object: enum {cls_name!r} is empty")
            return members[0], 0
        if not dataclasses.is_dataclass(cls):
            raise HarnessRefused(
                f"object: {cls_name!r} is neither dataclass nor Enum")
        fields = {}
        contrib = 0
        for key, sub in (node.get("fields") or {}).items():
            val, sub_contrib = _mat(sub, n, target_module, cleanups)
            fields[key] = val
            contrib += sub_contrib
        try:
            return cls(**fields), contrib
        except Exception as exc:
            raise HarnessRefused(
                f"object: constructing {cls_name!r} failed: {exc}") from exc
    if ntype == "ast":
        return _materialize_ast(node, n), n
    if ntype == "path":
        text = str(node.get("text", "x"))
        tmpdir = tempfile.mkdtemp(prefix="harness-")
        cleanups.append(tmpdir)
        suffix = str(node.get("suffix") or ".txt")
        path = os.path.join(tmpdir, f"input{suffix}")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join([text] * n))
        if node.get("path_type") == "path":
            return Path(path), n
        return path, n
    raise HarnessRefused(f"spec: unknown node type {ntype!r}")


def _materialize_ast(node, n: int):
    """Build a scaled stdlib ast node of the requested class."""
    _ast_mod = _ast
    cls_name = str(node.get("ast_class") or "Module")
    cls = getattr(_ast_mod, cls_name, None)
    if cls is None or not (isinstance(cls, type)
                           and issubclass(cls, _ast_mod.AST)):
        raise HarnessRefused(f"ast: {cls_name!r} is not an ast class")
    if cls_name == "Module":
        from profilers import run_big_o

        return run_big_o._ast_sample(n)
    if cls_name == "FunctionDef":
        body = [_ast_mod.Pass() for _ in range(max(n, 1))]
        fn = cls(name="f", args=_ast_mod.arguments(
            posonlyargs=[], args=[], vararg=None, kwonlyargs=[],
            kw_defaults=[], kwarg=None, defaults=[]),
            body=body, decorator_list=[], returns=None)
        return _ast_mod.fix_missing_locations(fn)
    if cls_name == "ClassDef":
        body = [_ast_mod.Pass() for _ in range(max(n, 1))]
        node_obj = cls(name="C", bases=[], keywords=[], body=body,
                       decorator_list=[])
        return _ast_mod.fix_missing_locations(node_obj)
    probe = cls()
    if hasattr(probe, "body"):
        probe.body = [_ast_mod.Pass() for _ in range(max(n, 1))]
        return _ast_mod.fix_missing_locations(probe)
    raise HarnessRefused(f"ast: cannot scale {cls_name!r}")


def tierb_build_fn(spec, target_module):
    """`build(n) -> (args, kwargs, cleanups, sized_total)` from a spec."""
    _args_spec = spec.get("args") or []
    _kwargs_spec = spec.get("kwargs") or {}
    _mat = _materialize_node
    if not isinstance(_args_spec, list) or not isinstance(_kwargs_spec, dict):
        raise HarnessRefused("spec: args must be list, kwargs object")

    def build(n: int):
        cleanups: list = []
        args = []
        sized = 0
        for node in _args_spec:
            val, contrib = _mat(node, n, target_module, cleanups)
            args.append(val)
            sized += contrib
        kwargs = {}
        for key, node in _kwargs_spec.items():
            val, contrib = _mat(node, n, target_module, cleanups)
            kwargs[key] = val
            sized += contrib
        sized += llm_harness._sized_total(args, kwargs)
        return args, kwargs, cleanups, sized

    return build


def _rmtree(path: str) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)


def _smoke_one(build, n: int, _rm, _guard) -> int:
    with _guard():
        _args, _kwargs, cleanups, sized = build(n)
    for path in cleanups:
        _rm(path)
    return sized


def tierb_smoke(build) -> None:
    """Monotonic sized-total check over materialized Tier-B args."""
    _sizes = llm_harness._VALIDATE_SIZES
    _rm = _rmtree
    _guard = offline_guard
    totals = [_smoke_one(build, n, _rm, _guard) for n in _sizes]
    if totals[-1] <= 0 or any(b <= a for a, b in zip(totals, totals[1:])):
        raise HarnessRefused(
            f"bad-fit: Tier-B sized total does not grow ({totals})")


def adapter_for(file_path: str, func_name: str, target_module, target_func,
                harness_dir: Path | None = None, trusted: bool = False):
    """Return (adapter, shape_desc, manifest_sha) for a harness entry.

    Returns (None, "", None) when no entry exists. Raises
    HarnessRefused when an entry exists but must not be used.
    """
    _load = load_manifest
    _check = _check_entry
    _name = MANIFEST_NAME
    if harness_dir is None:
        harness_dir = discover(file_path)
    if harness_dir is None or not (harness_dir / _name).is_file():
        return None, "", None
    manifest, manifest_sha = _load(harness_dir)
    key = entry_key(repo_root_of(harness_dir), file_path, func_name)
    entry = manifest.get("entries", {}).get(key)
    if entry is None:
        return None, "", None
    if not is_trusted(trusted):
        raise HarnessRefused("untrusted-harness")
    raw, kind = _check(entry, harness_dir, file_path, func_name)
    if kind == "tierA":
        code = raw.decode("utf-8", errors="replace")
        with offline_guard():
            build_fn = llm_harness.validate_build_input(code, None)
        adapter = llm_harness.bind_adapter(build_fn, target_func)
        return adapter, f"harness tierA {entry.get('builder')}", manifest_sha
    try:
        spec = json.loads(raw)
    except ValueError as exc:
        raise HarnessRefused(f"spec-malformed: {exc}") from exc
    if not isinstance(spec, dict):
        raise HarnessRefused("spec-malformed: top level must be an object")
    build = tierb_build_fn(spec, target_module)
    tierb_smoke(build)
    _rm = _rmtree
    _guard = offline_guard

    def adapter(data, _build=build, _target=target_func):
        with _guard():
            args, kwargs, cleanups, _sized = _build(len(data))
        try:
            return _target(*args, **kwargs)
        finally:
            for path in cleanups:
                _rm(path)

    return adapter, f"harness tierB {entry.get('builder')}", manifest_sha


def _median_time(adapter, n: int, reps: int, _now, _median) -> float:
    data = list(range(n))

    def _batch(count: int) -> float:
        t0 = _now()
        for _ in range(count):
            adapter(data)
        return (_now() - t0) / count

    # Adaptive reps: a median over sub-millisecond totals is timer
    # noise (the tripwire would flake on honest linear work), so grow
    # the batch until one batch measures at least ~5ms.
    batch = _batch(reps)
    total_reps = reps
    while batch * total_reps < 0.005 and total_reps < 300:
        step = total_reps * 2
        batch = _batch(step)
        total_reps += step
    return batch


def time_ratio(adapter, sizes=(10, 1000), reps=3) -> float:
    """Median wall time at max size / min size (bad-fit tripwire input)."""
    _now = time.perf_counter
    _median = statistics.median
    _mt = _median_time
    medians = [_mt(adapter, n, reps, _now, _median) for n in sizes]
    if medians[0] <= 0:
        return float("inf")
    return medians[1] / medians[0]


def fits_consistent(rank_a: int, rank_b: int) -> bool:
    """Shifted-window fit verification: ranks must agree within 1."""
    return abs(rank_a - rank_b) <= 1
