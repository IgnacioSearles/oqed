"""Problems for training and evaluation: one C function each, with the clang
-O3 code to beat stored alongside, as JSON lines.

A problem becomes a `Target` by writing it out as a target directory (see
`Problem.target`), so every tool that takes a target takes a problem.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from .lock import _toml_str
from .targets import ArgType, RetType, Target, load_target

Split = Literal["train", "eval"]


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


def read(path: Path) -> list[Problem]:
    with path.open() as f:
        return [Problem.model_validate_json(line) for line in f if line.strip()]


def write(path: Path, problems: list[Problem]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for p in problems:
            f.write(p.model_dump_json() + "\n")
