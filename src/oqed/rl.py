"""The reward for reinforcement learning: one model reply graded against
clang -O3, fast enough to run on every rollout.

The grade goes through the search's own checks (parse, assemble, ISA,
differential test) and then estimates speed. Wrong code scores 0; correct
code earns `CORRECT_CREDIT` plus a share of the rest that grows with the log
of its speedup, full at `SPEEDUP_CAP`. The SMT proof is left to evaluation:
it is too slow for a reward.

Speed is timed on this CPU, alternating with the reference. A function of
register arguments runs as a chain of inlined copies (`harness.chain_kernel`),
which times its latency; timed per call, it would sit on the call's own
overhead with clang's code. A function over buffers is timed per call over
memory inputs. A speedup within `MEASURED_NOISE` of 1 is a tie: timing noise
must never pay. llvm-mca only describes the reference in the prompt: its
estimates rewarded code that is slower on the CPU.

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
from .targets import ARG_REGS, Target
from .toolchain import DEFAULT_MARCH, DEFAULT_MCPU, ToolError, assemble, compile_to_asm, mca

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
    "Speed: measured on this CPU against the clang output, as latency from the arguments to the "
    "result (as time per call when the function takes a buffer); within 10% counts as a tie. Wrong "
    "code scores nothing, so correctness comes first."
)


def agent_note(max_checks: int | None = None, max_analyses: int | None = None) -> str:
    """The tools' instructions. With `max_checks`, the budget is stated: a model that does not know it
    spends its turns on checks the environment refuses and never answers. With `max_analyses`, the
    `analyze` tool is offered."""
    limit = f"You may call it at most {max_checks} times." if max_checks is not None else "Calls are limited."
    note = (
        "You have a `check` tool. Pass it a function body (what you would put in <asm>) and it says "
        "whether the code assembles, whether it matches the C on the test inputs (or the first input "
        f"where it doesn't), and how fast it is against clang -O3. {limit} Your final reply, "
        "in the format above, is the answer that gets graded: if you change a body after checking it, "
        "check it again, since a wrong final answer scores nothing."
    )
    if max_analyses:
        note += (
            " You also have an `analyze` tool: pass it a body and it shows llvm-mca's estimate of "
            "where the cycles go (the critical dependency chain, port pressure, each instruction's "
            "latency) beside clang's numbers. It is an estimate that does not test or time anything. "
            f"You may call it at most {max_analyses} times."
        )
    return note


def agent_system(max_checks: int | None = None, max_analyses: int | None = None) -> str:
    return f"{SYSTEM}\n\n{agent_note(max_checks, max_analyses)}"


AGENT_NOTE = agent_note()
AGENT_SYSTEM = agent_system()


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


# The parts of an llvm-mca report worth a model's context: the bottleneck summary and the critical
# sequence, then each instruction's latency. The per-port pressure tables after them are long and say
# little more.
_MCA_FROM = ("Cycles with backend pressure", "No resource or data dependency bottlenecks")
_MCA_TABLE = "Instruction Info:"
_MCA_END = "Resources:"


def _bottlenecks(report: str) -> str:
    start = min((i for i in (report.find(m) for m in _MCA_FROM) if i >= 0), default=-1)
    table = report.find(_MCA_TABLE)
    end = report.find(_MCA_END, max(table, 0))
    if start < 0 or table < 0:
        return report[:3000].strip()
    return (report[start:table].strip() + "\n\n" + report[table : end if end > 0 else None].strip()).strip()


def _estimate_line(who: str, r) -> str:
    return (
        f"{who}: {r.instructions} instructions, {r.uops} uops, latency ~{r.latency} cycles, "
        f"~{r.rthroughput} cycles per call back to back"
    )


def analyze(target: Target, ref: Reference, asm: str, mcpu: str = DEFAULT_MCPU) -> str:
    """The `analyze` tool: llvm-mca's static picture of a body beside clang's, to reason about where
    the cycles go. It informs and never grades: its estimates disagreed with the CPU too often to be
    paid (see the module docstring), so it says so to the model."""
    try:
        _, body = parse_reply(f"<asm>\n{asm}\n</asm>", target.function)
    except ParseError as e:
        return f"parse: {e}"
    body, _ = _fix(body, relocations=False)
    try:
        if not assemble(body):
            return "assemble: the body has no instructions"
    except ToolError as e:
        return _assemble_failure(body, e)
    try:
        mine = mca(body, target, mcpu)
    except ToolError as e:
        return f"llvm-mca could not read the body: {str(e).strip().splitlines()[-1][:300]}"
    lines = [
        f"llvm-mca estimate for {mcpu}: a static model, not the graded timing. It reads the body as "
        "one straight line, so it does not follow branches or loops; only `check` measures speed.",
        _estimate_line("yours", mine),
    ]
    try:
        lines.append(_estimate_line("clang -O3", mca(ref.asm, target, mcpu)))
    except ToolError:
        pass
    return "\n".join(lines) + "\n\nWhere the cycles go in yours:\n" + _bottlenecks(mine.report)


def score(speedup: float) -> float:
    gain = min(max(math.log(speedup) / math.log(SPEEDUP_CAP), 0.0), 1.0)
    return round(CORRECT_CREDIT + (1 - CORRECT_CREDIT) * gain, 4)


def _timed_speedup(target: Target, ref: Reference, ref_code: bytes, asm: str, code: bytes) -> float:
    """Clang's time over the candidate's, on this CPU. A function of register arguments is timed as a chain
    of inlined copies (`harness.chain_kernel`): timed per call, both would sit on the call's own overhead,
    longer than most such functions take. Functions over buffers are timed per call, over memory inputs."""
    if target.has_memory or len(target.args) > len(ARG_REGS):
        return harness.speedup(ref_code, code, target)
    return harness.chained_speedup(ref.asm, asm, target)


def _assemble_failure(asm: str, e: ToolError) -> str:
    errs = fixup.errors(asm)
    detail = "; ".join(x.describe() for x in errs[:4]) or str(e).splitlines()[-1].split("Error: ")[-1]
    return f"assemble: {detail}"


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
        return fail("assemble", _assemble_failure(asm, e))
    if not code:  # only comments, labels or directives: nothing to run
        return fail("assemble", "assemble: the body has no instructions")
    if bad := forbidden_instructions(code) or isa_violations(code, march):
        return fail("isa", "isa: not allowed: " + ", ".join(bad))

    ref_code = assemble(ref.asm)
    res = harness.difftest(target, ref_code, code)
    if not res.passed:
        return fail("test", _describe_failure("test", res.reason, res.counterexample))

    try:
        measured = _timed_speedup(target, ref, ref_code, asm, code)
    except (RuntimeError, ToolError) as e:
        return fail("benchmark", f"benchmark: {e}")
    # Timing on a busy machine wobbles a few percent even when paired: inside the band it is a tie, so copying
    # the reference can never earn more than correctness.
    speedup = 1.0 if 1 / MEASURED_NOISE < measured < MEASURED_NOISE else round(measured, 3)
    return Grade(
        score=score(speedup),
        stage="ok",
        feedback=f"correct; measured {speedup}x the speed of clang -O3 (timed alternating with it)",
        speedup=speedup,
        speed_source="measured",
        asm=asm,
    )
