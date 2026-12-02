"""The reward for reinforcement learning: one model reply graded against
clang -O3, fast enough to run on every rollout.

The grade goes through the search's own checks (parse, assemble, ISA,
differential test) and then estimates speed. Wrong code scores 0; correct
code earns `CORRECT_CREDIT` plus a share of the rest that grows with the log
of its speedup, full at `SPEEDUP_CAP`. The SMT proof and inlined timing are
left to evaluation: they are too slow for a reward.

Speed comes from llvm-mca when neither the reference nor the candidate has a
loop. llvm-mca reads a block as straight-line code and never follows a
branch, so a loop costs it one iteration; a candidate that trades an
instruction for a loop would look fast. Code with a loop, and any function
that takes a buffer, is timed in the harness instead, alternating with the
reference, and a measured speedup within `MEASURED_NOISE` of 1 is a tie:
timing noise must never pay.

`feedback` says what went wrong in the words the search uses in its
prompts, so a multi-turn environment can hand it back to the model.
"""

from __future__ import annotations

import math
from typing import Literal

from pydantic import BaseModel

from . import fixup, harness
from .isa import forbidden_instructions, isa_violations
from .prompt import SYSTEM, BaselineInfo, ParseError, parse_reply, target_context
from .search import _describe_failure, _fix
from .targets import Target
from .toolchain import DEFAULT_MARCH, DEFAULT_MCPU, ToolError, assemble, compile_to_asm, mca
from .verify import loop_heads

CORRECT_CREDIT = 0.1  # what correct code earns at any speed
SPEEDUP_CAP = 4.0  # the speedup that earns full reward
MEASURED_NOISE = 1.10  # measured speedups closer to 1 than this count as a tie

Stage = Literal["parse", "assemble", "isa", "test", "benchmark", "ok"]


class Reference(BaseModel):
    """clang -O3 for one target, computed once and stored with the problem."""

    asm: str  # with its constant pools, so it runs alone
    mca_latency: float  # 0.0 when llvm-mca could not read the listing


class Grade(BaseModel):
    score: float  # in [0, 1]
    stage: Stage  # where it failed, or "ok"
    feedback: str
    speedup: float | None = None  # over clang -O3, for correct code
    speed_source: Literal["mca", "measured"] | None = None
    asm: str | None = None  # the parsed (and assembler-fixed) body


def reference(target: Target, march: str = DEFAULT_MARCH, mcpu: str = DEFAULT_MCPU) -> Reference:
    asm = compile_to_asm(target, "clang", march, constants=True)
    try:
        latency = mca(asm, target, mcpu).latency
    except ToolError:
        latency = 0.0
    return Reference(asm=asm, mca_latency=latency)


SPEED_NOTE = (
    "Speed: for straight-line code on both sides, llvm-mca latency on this CPU against the clang "
    "output; when either has a loop, or the function takes a buffer, measured time per call. Wrong "
    "code scores nothing, so correctness comes first."
)


AGENT_NOTE = (
    "You have a `check` tool. Pass it a function body (what you would put in <asm>) and it says "
    "whether the code assembles, whether it matches the C on the test inputs (or the first input "
    "where it doesn't), and how fast it is against clang -O3. Calls are limited. Your final reply, "
    "in the format above, is the answer that gets graded."
)
AGENT_SYSTEM = f"{SYSTEM}\n\n{AGENT_NOTE}"


def messages(target: Target, ref: Reference, agent: bool = False) -> list[dict]:
    """The prompt for a problem: the C, the clang -O3 code to beat, and (for
    buffers) the memory contract. With `agent`, the system turn also explains
    the `check` tool. Training and evaluation use it."""
    base = BaselineInfo(compiler="clang", asm=ref.asm, mca_latency=ref.mca_latency, mca_rthroughput=0.0,
                        measured_latency=None)  # fmt: skip
    context = target_context(target, [base], "", SPEED_NOTE)
    return [
        {"role": "system", "content": AGENT_SYSTEM if agent else SYSTEM},
        {"role": "user", "content": f"{context}\n\nWrite a faster equivalent of the compiler output."},
    ]


def check(
    target: Target, ref: Reference, asm: str, march: str = DEFAULT_MARCH, mcpu: str = DEFAULT_MCPU
) -> str:
    """The `check` tool: the feedback grading `asm` as a final answer would
    give, without the score, so checking teaches nothing grading wouldn't."""
    return grade(target, ref, f"<asm>\n{asm}\n</asm>", march, mcpu).feedback


def score(speedup: float) -> float:
    gain = min(max(math.log(speedup) / math.log(SPEEDUP_CAP), 0.0), 1.0)
    return round(CORRECT_CREDIT + (1 - CORRECT_CREDIT) * gain, 4)


def grade(
    target: Target, ref: Reference, reply: str, march: str = DEFAULT_MARCH, mcpu: str = DEFAULT_MCPU
) -> Grade:
    """Grade one model reply. Raises when the reference itself fails in the
    harness: that is a bad problem, not a bad answer."""
    try:
        _, asm = parse_reply(reply, target.function)
    except ParseError as e:
        return Grade(score=0.0, stage="parse", feedback=f"parse: {e}")
    asm, _ = _fix(asm, relocations=False)

    def fail(stage: Stage, feedback: str) -> Grade:
        return Grade(score=0.0, stage=stage, feedback=feedback, asm=asm)

    try:
        code = assemble(asm)
    except ToolError as e:
        errs = fixup.errors(asm)
        detail = "; ".join(x.describe() for x in errs[:4]) or str(e).splitlines()[-1].split("Error: ")[-1]
        return fail("assemble", f"assemble: {detail}")
    if not code:  # only comments, labels or directives: nothing to run
        return fail("assemble", "assemble: the body has no instructions")
    if bad := forbidden_instructions(code) or isa_violations(code, march):
        return fail("isa", "isa: not allowed: " + ", ".join(bad))

    ref_code = assemble(ref.asm)
    res = harness.difftest(target, ref_code, code)
    if not res.passed:
        return fail("test", _describe_failure("test", res.reason, res.counterexample))

    estimable = not target.has_memory and not loop_heads(code) and not loop_heads(ref_code)
    if estimable and ref.mca_latency > 0:
        try:
            est = mca(asm, target, mcpu)
        except ToolError:
            est = None  # llvm-mca can't read some asm gas takes; time it instead
        if est is not None and est.latency > 0:
            speedup = round(ref.mca_latency / est.latency, 3)
            return Grade(
                score=score(speedup),
                stage="ok",
                feedback=f"correct; llvm-mca latency {est.latency} vs clang -O3 {ref.mca_latency} "
                f"({speedup}x)",
                speedup=speedup,
                speed_source="mca",
                asm=asm,
            )
    try:
        measured = harness.speedup(ref_code, code, target)
    except RuntimeError as e:
        return fail("benchmark", f"benchmark: {e}")
    # Timing on a busy machine wobbles a few percent even when paired: inside the band it is a tie, so copying
    # the reference can never earn more than correctness.
    speedup = 1.0 if 1 / MEASURED_NOISE < measured < MEASURED_NOISE else round(measured, 3)
    return Grade(
        score=score(speedup),
        stage="ok",
        feedback=f"correct; measured {speedup}x the speed of clang -O3 (timed per call, alternating with it)",
        speedup=speedup,
        speed_source="measured",
        asm=asm,
    )
