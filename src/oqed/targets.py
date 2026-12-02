"""Benchmark target definitions: `benchmarks/<name>/func.c` (or `func.cpp`
for C++) + `meta.toml`."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, model_validator

IntType = Literal["i8", "u8", "i16", "u16", "i32", "u32", "i64", "u64"]
# An argument is an IntType or a buffer: a pointer to elements of an IntType,
# as many as a literal (`u8[24]`, which also stands for a flat struct of 24
# bytes) or as another argument holds (`u32[b]`). See `buffer`.
ArgType = str
RetType = IntType | Literal["void"]

_BUFFER = re.compile(r"(?P<elem>[iu](?:8|16|32|64))\[(?P<count>[1-9]\d*|[a-d])\]")

BENCHMARKS_DIR = Path(__file__).resolve().parents[2] / "benchmarks"

# System V AMD64 integer argument registers, in order.
ARG_REGS = ["rdi", "rsi", "rdx", "rcx", "r8", "r9"]
MAX_ARGS = 4  # for the harness oracle and inline blocks; the project oracle takes more


def bit_width(t: IntType) -> int:
    return int(t[1:])


def is_signed(t: IntType) -> bool:
    return t[0] == "i"


class Buffer(BaseModel):
    elem: IntType
    count: int | None = None  # a fixed number of elements
    count_arg: int | None = None  # or the index of the argument that holds it

    @property
    def elem_bytes(self) -> int:
        return bit_width(self.elem) // 8


def buffer(arg: ArgType) -> Buffer | None:
    """The buffer an argument points to, or None for an integer argument."""
    m = _BUFFER.fullmatch(arg)
    if not m:
        return None
    c = m["count"]
    if c.isdigit():
        return Buffer(elem=m["elem"], count=int(c))
    return Buffer(elem=m["elem"], count_arg=ord(c) - ord("a"))


class Target(BaseModel):
    name: str
    function: str
    category: str
    args: list[ArgType]
    ret: RetType
    loop_free: bool
    source: str
    license: str
    c_source: str
    path: Path
    reference_asm: str | None = None
    # "harness": integers in registers, run in isolation, provable.
    # "project": takes pointers, returns void or reads global data; judged by
    # building the project with the candidate and running its test command.
    oracle: str = "harness"
    ret_c: str | None = None  # C return type when `ret` stands in for void or a pointer
    project: str | None = None  # project root, for the project oracle
    slice_sha: str | None = None  # hash of func.c's declarations, to spot source changes
    lang: str = "c"  # "c" or "c++"
    # C++: the function's symbol (mangled) and qualified name (`ns::Class::f`);
    # in C both are `function`.
    symbol: str | None = None
    qualified: str | None = None
    std: str | None = None  # the build's -std=, for compiling the slice

    @model_validator(mode="after")
    def _check_args(self) -> Target:
        for i, a in enumerate(self.args):
            b = buffer(a)
            if b is None:
                if a not in get_args(IntType):
                    raise ValueError(f"argument {i}: {a!r} is neither an integer type nor a buffer")
            elif b.count_arg is not None and (
                b.count_arg >= len(self.args) or buffer(self.args[b.count_arg]) is not None
            ):
                raise ValueError(f"argument {i}: {a!r} needs an integer argument to hold its length")
        return self

    @property
    def has_memory(self) -> bool:
        """Takes a pointer: run with an arena, never proven."""
        return any(buffer(a) for a in self.args)

    @property
    def c_file(self) -> Path:
        return self.path / ("func.cpp" if self.lang == "c++" else "func.c")

    @property
    def sym(self) -> str:
        return self.symbol or self.function


def load_target(name_or_path: str | Path) -> Target:
    path = Path(name_or_path)
    if not path.is_dir():
        path = BENCHMARKS_DIR / str(name_or_path)
    meta = tomllib.loads((path / "meta.toml").read_text())
    if len(meta["args"]) > MAX_ARGS and meta.get("oracle") != "project":
        raise ValueError(f"{path.name}: at most {MAX_ARGS} register arguments supported")
    ref = path / "reference.S"
    cpp = (path / "func.cpp").exists()
    if cpp:
        meta.setdefault("lang", "c++")
    return Target(
        name=path.name,
        c_source=(path / ("func.cpp" if cpp else "func.c")).read_text(),
        path=path,
        reference_asm=ref.read_text() if ref.exists() else None,
        **meta,
    )


def load_all() -> list[Target]:
    return [load_target(p) for p in sorted(BENCHMARKS_DIR.iterdir()) if (p / "meta.toml").exists()]


_C_TYPES = {f"{s}{w}": f"{'' if s == 'i' else 'u'}int{w}_t" for s in "iu" for w in (8, 16, 32, 64)}


def _c_param(t: ArgType, name: str) -> str:
    b = buffer(t)
    return f"{_C_TYPES[b.elem]} *{name}" if b else f"{_C_TYPES[t]} {name}"


def c_signature(target: Target) -> str:
    args = ", ".join(_c_param(t, chr(ord("a") + i)) for i, t in enumerate(target.args))
    ret = "void" if target.ret == "void" else _C_TYPES[target.ret]
    return f"{ret} {target.function}({args})"
