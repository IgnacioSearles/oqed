"""Problems for training and evaluation: one C function each, with the clang
-O3 code to beat stored alongside, as JSON lines.

A problem becomes a `Target` by writing it out as a target directory (see
`Problem.target`), so every tool that takes a target takes a problem.

`finish` is the bar every source of problems shares: the function must run
alone in the harness (no calls or globals), compile to enough instructions
to leave something to win, not crash, not be constant, and give the same
results under clang and gcc (a difference usually means undefined behavior,
which would make "correct" ambiguous).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from . import harness
from .isa import forbidden_instructions, isa_violations
from .lock import _toml_str
from .targets import ArgType, RetType, Target, load_target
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

Split = Literal["train", "eval"]
MIN_INSTRUCTIONS = 4  # clang code shorter than this leaves nothing to win


class Problem(BaseModel):
    name: str  # unique within a problem set; a valid directory name
    function: str
    args: list[ArgType]
    ret: RetType
    c_source: str  # the whole func.c
    loop_free: bool  # clang -O3 has no loop
    source: str  # where it comes from: "exebench" or "generated"
    origin: str  # repository path at a commit, or generator and seed
    license: str  # SPDX id of the code
    split: Split
    ref_asm: str  # clang -O3, with its constant pools
    mca_latency: float  # of ref_asm; 0.0 when llvm-mca could not read it

    def target(self, root: Path) -> Target:
        """This problem as a target directory under `root`."""
        d = root / self.name
        d.mkdir(parents=True, exist_ok=True)
        (d / "func.c").write_text(self.c_source)
        meta = {
            "function": self.function,
            "category": self.source,
            "loop_free": self.loop_free,
            "source": self.origin,
            "license": self.license,
        }
        lines = [f"{k} = {json.dumps(v)}" for k, v in meta.items()]
        lines += [f"args = [{', '.join(map(_toml_str, self.args))}]", f"ret = {_toml_str(self.ret)}"]
        (d / "meta.toml").write_text("\n".join(lines) + "\n")
        return load_target(d)


def finish(draft: Problem, work: Path) -> Problem | str:
    """`draft` with its clang -O3 code filled in, or why it is no problem.
    Its target directory goes under `work`."""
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
    try:
        latency = mca(asm, target, DEFAULT_MCPU).latency
    except ToolError:
        latency = 0.0
    return draft.model_copy(
        update={"ref_asm": asm, "loop_free": not loop_heads(code), "mca_latency": latency}
    )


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


def dedupe(problems: list[Problem]) -> tuple[list[Problem], int]:
    """The first problem per distinct (signature, clang -O3 code), and how
    many were dropped as duplicates."""
    seen: set[tuple] = set()
    out = []
    for p in problems:
        key = (tuple(p.args), p.ret, p.ref_asm)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out, len(problems) - len(out)


def read(path: Path) -> list[Problem]:
    with path.open() as f:
        return [Problem.model_validate_json(line) for line in f if line.strip()]


def write(path: Path, problems: list[Problem]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for p in problems:
            f.write(p.model_dump_json() + "\n")
