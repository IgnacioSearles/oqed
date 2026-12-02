"""Random C functions, to widen the problem set beyond what real code covers:
integer expressions, short bounded loops, and loops over a buffer.

Arithmetic runs in an unsigned type, so nothing overflows into undefined
behavior; signed arguments are converted on the way in and the result on
the way out (implementation-defined, and the same in clang and gcc). Shift
counts are constants below the width. The same `problems.finish` bar as
real code applies, which drops what comes out constant or trivially short.
"""

from __future__ import annotations

import hashlib
import random
import tempfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from .problems import Problem, Split, dedupe, finish
from .targets import bit_width

SCALARS = ["u32", "i32", "u64", "i64", "u16", "i16", "u8", "i8"]
_C = {f"{s}{w}": f"{'' if s == 'i' else 'u'}int{w}_t" for s in "iu" for w in (8, 16, 32, 64)}
CONSTANTS = [1, 2, 3, 5, 7, 8, 15, 16, 31, 255, 0xFF00, 0x5555, 0x0F0F0F0F, 0x80000000, 0xFFFF0000, 1000, 10]
EVAL_SHARE = 10


class _Expr:
    """Builds a random expression in unsigned type `w` (32 or 64 bits)."""

    def __init__(self, rng: random.Random, width: int, leaves: list[str]):
        self.rng, self.width, self.leaves = rng, width, leaves
        self.ty = f"uint{width}_t"

    def leaf(self) -> str:
        r = self.rng
        if r.random() < 0.7:
            return r.choice(self.leaves)
        return f"({self.ty}){r.choice(CONSTANTS)}u"

    def build(self, depth: int) -> str:
        r = self.rng
        if depth == 0 or r.random() < 0.15:
            return self.leaf()
        a, b = self.build(depth - 1), self.build(depth - 1)
        k = r.randrange(1, self.width)
        form = r.choice(
            [
                "+",
                "-",
                "*",
                "&",
                "|",
                "^",
                "shl",
                "shr",
                "rot",
                "not",
                "neg",
                "min",
                "max",
                "cmp",
                "sel",
                "pop",
            ]
        )
        match form:
            case "+" | "-" | "*" | "&" | "|" | "^":
                return f"({a} {form} {b})"
            case "shl":
                return f"({self.ty})({a} << {k})"
            case "shr":
                return f"({a} >> {k})"
            case "rot":
                return f"({self.ty})(({a} << {k}) | ({a} >> {self.width - k}))"
            case "not":
                return f"({self.ty})~{a}"
            case "neg":
                return f"({self.ty})-{a}"
            case "min":
                return f"({a} < {b} ? {a} : {b})"
            case "max":
                return f"({a} > {b} ? {a} : {b})"
            case "cmp":
                op = r.choice(["<", "<=", "==", "!=", ">"])
                return f"({self.ty})({a} {op} {b})"
            case "sel":
                c = self.build(depth - 1)
                return f"(({c} & {1 << r.randrange(self.width)}u) ? {a} : {b})"
            case _:
                fn = "__builtin_popcount" if self.width == 32 else "__builtin_popcountll"
                return f"({self.ty}){fn}({a})"


def _signature(rng: random.Random, n_args: int) -> tuple[list[str], str]:
    return [rng.choice(SCALARS) for _ in range(n_args)], rng.choice(SCALARS[:4] + ["u8", "i16"])


def generate(seed: int) -> tuple[str, list[str], str]:
    """(C source, argument types, return type) of function `gen_<seed>`."""
    rng = random.Random(seed)
    name = f"gen_{seed}"
    kind = rng.choices(["expr", "loop", "buffer"], weights=[5, 2, 2])[0]
    if kind == "buffer":
        elem = rng.choice(["u8", "u16", "u32", "i32", "i16", "u64"])
        width = 64 if bit_width(elem) == 64 else 32
        e = _Expr(rng, width, ["acc", "x", "acc", f"(uint{width}_t)i"])
        update = e.build(rng.randrange(2, 4))
        writes = rng.random() < 0.4
        ty, et = f"uint{width}_t", _C[elem]
        if writes:
            body = (
                f"void {name}({et} *p, size_t n) {{\n    {ty} acc = 0;\n"
                f"    for (size_t i = 0; i < n; i++) {{\n        {ty} x = ({ty})p[i];\n"
                f"        acc = {update};\n        p[i] = ({et})acc;\n    }}\n}}\n"
            )
            return body, [f"{elem}[b]", "u64"], "void"
        ret = "u64" if width == 64 else "u32"
        body = (
            f"{_C[ret]} {name}(const {et} *p, size_t n) {{\n    {ty} acc = 0;\n"
            f"    for (size_t i = 0; i < n; i++) {{\n        {ty} x = ({ty})p[i];\n"
            f"        acc = {update};\n    }}\n    return acc;\n}}\n"
        )
        return body, [f"{elem}[b]", "u64"], ret
    args, ret = _signature(rng, rng.randrange(1, 4))
    width = 64 if any(bit_width(t) == 64 for t in [*args, ret]) else 32
    ty = f"uint{width}_t"
    names = [chr(ord("a") + i) for i in range(len(args))]
    params = ", ".join(f"{_C[t]} {n}" for t, n in zip(args, names, strict=True))
    conv = "".join(f"    {ty} {n}_ = ({ty}){n};\n" for n in names)
    leaves = [f"{n}_" for n in names]
    if kind == "expr":
        e = _Expr(rng, width, leaves)
        result = e.build(rng.randrange(3, 6))
        body = f"{conv}    return ({_C[ret]})({result});\n"
    else:
        e = _Expr(rng, width, [*leaves, "acc", "acc", f"({ty})i"])
        trips = rng.choice([4, 8, 16, f"({leaves[0]} & 15)", f"({leaves[-1]} & 31)"])
        body = (
            f"{conv}    {ty} acc = {_Expr(rng, width, leaves).build(1)};\n"
            f"    for ({ty} i = 0; i < {trips}; i++)\n        acc = {e.build(rng.randrange(2, 4))};\n"
            f"    return ({_C[ret]})acc;\n"
        )
    return f"{_C[ret]} {name}({params}) {{\n{body}}}\n", args, ret


def split_of(seed: int) -> Split:
    h = int(hashlib.sha256(f"gen:{seed}".encode()).hexdigest()[:8], 16)
    return "eval" if h % EVAL_SHARE == 0 else "train"


def problem(seed: int, work: Path) -> Problem | str:
    """Generated function `seed` as a problem, or why it was dropped."""
    src, args, ret = generate(seed)
    draft = Problem(
        name=f"gen_{seed}",
        function=f"gen_{seed}",
        args=args,
        ret=ret,
        c_source=f"#include <stddef.h>\n#include <stdint.h>\n\n{src}",
        loop_free=True,
        source="generated",
        origin=f"oqed.gen seed {seed}",
        license="CC0-1.0",
        split=split_of(seed),
        ref_asm="",
        mca_latency=0.0,
    )
    return finish(draft, work)


def _problem_one(args: tuple[int, str]) -> Problem | str:
    seed, work = args
    try:
        return problem(seed, Path(work))
    except Exception as e:  # one bad seed must not stop a run of thousands
        return f"error: {type(e).__name__}"


def generate_problems(seeds: range, workers: int = 8) -> tuple[list[Problem], Counter]:
    """Problems for `seeds`, deduplicated, and how many were dropped why."""
    stats: Counter = Counter()
    kept = []
    with tempfile.TemporaryDirectory() as work, ProcessPoolExecutor(workers) as pool:
        for res in pool.map(_problem_one, ((s, work) for s in seeds), chunksize=16):
            if isinstance(res, str):
                stats[res] += 1
            else:
                kept.append(res)
    out, stats["duplicate"] = dedupe(kept)
    stats["kept"] = len(out)
    return out, stats
