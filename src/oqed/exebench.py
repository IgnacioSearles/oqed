"""Import real C functions from ExeBench (Armengol-Estapé et al., MAPS 2022):
functions from GitHub repositories, each with the declarations it needs to
compile.

ExeBench ships as zstd-compressed JSON lines (`*.jsonl.zst`), one function
per line under "text". Only functions oqed can run alone are kept: integer
arguments and integer pointers, an integer result (or void with a pointer to
write to), and clang -O3 code that needs no relocations (no calls to other
functions, no globals). A pointer's length is the next argument named like
a length (`n`, `len`, `size`, ...), or else one element; a guess the C
function disagrees with crashes on the harness's guard pages and is dropped.

Also dropped: functions that crash, return the same thing for every input,
compile to three instructions or fewer, or give different results under clang
and gcc (undefined behavior, usually), and duplicates of the same clang code.
Each function keeps its repository's license; only permissive licenses are
kept, since the problems get published. The train/eval split is by
repository, so near-copies within a repository land on the same side.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
import tempfile
from collections import Counter
from collections.abc import Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from . import harness
from .cc import _INT_TYPES, _ast
from .isa import forbidden_instructions, isa_violations
from .problems import Problem, Split
from .targets import MAX_ARGS, IntType, Target
from .toolchain import (
    DEFAULT_MARCH,
    DEFAULT_MCPU,
    ToolError,
    assemble,
    compile_to_asm,
    instruction_lines,
    mca,
)
from .verify import loop_heads

# SPDX ids of licenses that allow redistributing the code in a dataset.
PERMISSIVE = {
    "MIT",
    "MIT-0",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "Apache-2.0",
    "ISC",
    "Zlib",
    "Unlicense",
    "0BSD",
    "CC0-1.0",
    "BSL-1.0",
}
EVAL_SHARE = 10  # one repository in this many goes to eval
MIN_INSTRUCTIONS = 4  # clang code shorter than this leaves nothing to win
LENGTH_NAME = re.compile(r"(?i)^(n|len|length|size|sz|count|cnt|num|nelem|nelems|nmemb|nitems|width|w)$")
FIELDS = ("path", "fname", "func_def", "real_deps", "ref")  # what the import reads of a row
_DROPPED_SPECIFIERS = re.compile(r"\b(static|inline|__inline__|__inline|extern)\b")


def rows(paths: Iterable[Path]) -> Iterator[dict]:
    """ExeBench rows from `*.jsonl.zst` or `*.jsonl` files, or directories of them."""
    for p in paths:
        files = sorted(p.glob("*.jsonl*")) if p.is_dir() else [p]
        for f in files:
            if f.suffix == ".zst":
                import zstandard

                raw = zstandard.ZstdDecompressor().stream_reader(f.open("rb"))
                lines = io.TextIOWrapper(raw, encoding="utf-8")
            else:
                lines = f.open()
            with lines:
                for line in lines:
                    if line.strip():
                        text = json.loads(line)["text"]
                        yield {k: text.get(k) for k in FIELDS}


def repo(row: dict) -> str:
    return "/".join(row["path"].split("/")[:2])


def problem_name(row: dict) -> str:
    h = hashlib.sha256(f"{row['path']}:{row['fname']}".encode()).hexdigest()[:6]
    return re.sub(r"\W", "_", f"{repo(row).split('/')[0]}__{row['fname']}")[:60] + f"_{h}"


def _repo_of(p: Problem) -> str:
    return "/".join(p.origin.split("/")[:2])


def split_of(repository: str) -> Split:
    h = int(hashlib.sha256(repository.encode()).hexdigest()[:8], 16)
    return "eval" if h % EVAL_SHARE == 0 else "train"


def c_source(row: dict) -> str:
    """The function and its declarations, with `static`/`inline` dropped from
    its head so the compiler emits it even though nothing calls it."""
    fdef, name = row["func_def"], row["fname"]
    m = re.search(rf"\b{re.escape(name)}\s*\(", fdef)
    if m:
        fdef = _DROPPED_SPECIFIERS.sub("", fdef[: m.start()]) + fdef[m.start() :]
    deps = row.get("real_deps") or ""
    return f"#include <stddef.h>\n#include <stdint.h>\n{deps}\n{fdef}\n"


def _bare(t: str) -> str:
    return re.sub(r"\b(const|volatile|restrict|__restrict)\b", "", t).replace(" *", "*").strip()


def _scalar(t: str) -> IntType | None:
    s = _bare(t)
    return None if s == "bool" else _INT_TYPES.get(s)


def _pointee(t: str) -> IntType | None:
    s = _bare(t)
    return _scalar(s[:-1]) if s.endswith("*") and not s.endswith("**") else None


def signature(c_file: Path, name: str) -> tuple[list[tuple[str, str]], str] | None:
    """(parameter name, desugared type) per parameter, and the desugared
    return type, of the definition of `name`."""
    for d in _ast(c_file, name, ["-x", "c"]):
        if d.get("kind") != "FunctionDecl" or d.get("name") != name:
            continue
        inner = d.get("inner", [])
        if not any(x.get("kind") == "CompoundStmt" for x in inner):
            continue  # a declaration, not the definition
        params = [
            (x.get("name", ""), x["type"].get("desugaredQualType", x["type"]["qualType"]))
            for x in inner
            if x.get("kind") == "ParmVarDecl"
        ]
        ftype = d["type"].get("desugaredQualType", d["type"]["qualType"])
        return params, ftype.split("(", 1)[0].strip()
    return None


def arg_types(params: list[tuple[str, str]], ret: str) -> tuple[list[str], str] | str:
    """oqed argument and return types, or why the signature doesn't fit."""
    if not params or len(params) > MAX_ARGS:
        return "argument count"
    ints = {i for i, (_, t) in enumerate(params) if _scalar(t)}
    args: list[str] = []
    for i, (_, t) in enumerate(params):
        if i in ints:
            args.append(_scalar(t))  # type: ignore[arg-type]
            continue
        elem = _pointee(t)
        if elem is None:
            return "argument types"
        lengths = [j for j in ints if LENGTH_NAME.match(params[j][0])]
        after = [j for j in lengths if j > i]
        if lengths:
            j = (after or lengths)[0]
            args.append(f"{elem}[{chr(ord('a') + j)}]")
        else:
            args.append(f"{elem}[1]")
    out = "void" if _bare(ret) == "void" else _scalar(ret)
    if out is None:
        return "return type"
    if out == "void" and len(ints) == len(params):
        return "no result"
    return args, out


def convert(row: dict, work: Path) -> Problem | str:
    """One ExeBench row as a problem, or why it was dropped."""
    name = problem_name(row)
    draft = Problem(
        name=name,
        function=row["fname"],
        args=["u32"],
        ret="u32",
        c_source=c_source(row),
        loop_free=True,
        source="exebench",
        origin=f"{row['path']}@{row.get('ref') or 'master'}",
        license="unknown",
        split=split_of(repo(row)),
        ref_asm="",
        mca_latency=0.0,
    )
    d = work / name
    d.mkdir(parents=True, exist_ok=True)
    c_file = d / "func.c"
    c_file.write_text(draft.c_source)
    try:
        sig = signature(c_file, row["fname"])
    except ToolError:
        return "does not compile"
    if sig is None:
        return "does not compile"
    fit = arg_types(*sig)
    if isinstance(fit, str):
        return fit
    draft.args, draft.ret = fit
    try:
        target = draft.target(work)
        asm = compile_to_asm(target, "clang", constants=True)
        code = assemble(asm)
    except (ToolError, ValueError):
        return "calls or globals"
    if forbidden_instructions(code) or isa_violations(code, DEFAULT_MARCH):
        return "instructions"
    if len(instruction_lines(asm)) < MIN_INSTRUCTIONS:
        return "trivial"
    if why := _behavior(target, code):
        return why
    draft.ref_asm, draft.loop_free = asm, not loop_heads(code)
    try:
        draft.mca_latency = mca(asm, target, DEFAULT_MCPU).latency
    except ToolError:
        pass
    return draft


def _behavior(target: Target, code: bytes) -> str | None:
    try:
        results = harness.outcomes(target, code)
    except RuntimeError:
        return "crashes"
    if len(set(results)) == 1:
        return "constant"
    try:
        gcc = assemble(compile_to_asm(target, "gcc", constants=True))
    except ToolError:
        return "calls or globals"
    if not harness.difftest(target, code, gcc).passed:
        return "clang and gcc disagree"
    return None


def _convert_one(args: tuple[dict, str]) -> Problem | str:
    row, work = args
    try:
        return convert(row, Path(work))
    except Exception as e:  # one bad row must not stop an import of thousands
        return f"error: {type(e).__name__}"


def licenses(repos: Iterable[str], cache: Path | None = None) -> dict[str, str | None]:
    """Each repository's SPDX license id from GitHub (None: none detected,
    or the repository is gone). Results are kept in `cache`."""
    known: dict[str, str | None] = json.loads(cache.read_text()) if cache and cache.exists() else {}
    todo = sorted(set(repos) - known.keys())
    for k in range(0, len(todo), 50):
        batch = todo[k : k + 50]
        fields = []
        for i, r in enumerate(batch):
            owner, name = r.split("/", 1)
            ident = f"owner: {json.dumps(owner)}, name: {json.dumps(name)}"
            fields.append(f"r{i}: repository({ident}) {{ licenseInfo {{ spdxId }} }}")
        query = "query {" + " ".join(fields) + "}"
        # Missing repositories make gh exit non-zero with the rest still in stdout.
        cmd = ["gh", "api", "graphql", "-f", f"query={query}"]
        out = subprocess.run(cmd, check=False, capture_output=True, text=True)
        data = (json.loads(out.stdout).get("data") or {}) if out.stdout else {}
        if not data and out.returncode:
            raise RuntimeError(f"GitHub license lookup failed: {out.stderr.strip()[:200]}")
        for i, r in enumerate(batch):
            info = (data.get(f"r{i}") or {}).get("licenseInfo") or {}
            known[r] = info.get("spdxId")
        if cache:
            cache.write_text(json.dumps(known, indent=0, sort_keys=True))
    return known


def import_rows(
    source: Iterable[dict], workers: int = 8, license_cache: Path | None = None
) -> tuple[list[Problem], Counter]:
    """Convert, deduplicate and license-check ExeBench rows. Returns the
    problems and how many rows were dropped for each reason."""
    stats: Counter = Counter()
    kept: list[Problem] = []
    with tempfile.TemporaryDirectory() as work, ProcessPoolExecutor(workers) as pool:
        jobs = ((row, work) for row in sorted(source, key=lambda r: (r["path"], r["fname"])))
        for res in pool.map(_convert_one, jobs, chunksize=16):
            if isinstance(res, str):
                stats[res] += 1
            else:
                kept.append(res)
    seen: set[tuple] = set()
    unique = []
    for p in kept:
        key = (tuple(p.args), p.ret, p.ref_asm)
        if key in seen:
            stats["duplicate"] += 1
            continue
        seen.add(key)
        unique.append(p)
    found = licenses({_repo_of(p) for p in unique}, license_cache)
    out = []
    for p in unique:
        spdx = found.get(_repo_of(p))
        if spdx not in PERMISSIVE:
            stats["license"] += 1
            continue
        out.append(p.model_copy(update={"license": spdx}))
    stats["kept"] = len(out)
    return out, stats
