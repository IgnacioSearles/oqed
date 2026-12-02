"""SMT equivalence checking with angr (VEX lifting, symbolic execution) and Z3.

`check` decides whether a candidate is equivalent to the reference for every
input the System V ABI allows:

- Argument registers are shared symbolic values. For arguments narrower than
  64 bits only the low 32 bits are defined (narrow types are sign/zero
  extended to 32 bits); the upper bits are unconstrained.
- Every other general-purpose register also starts as a shared symbolic value,
  so code that reads garbage registers is not equivalent.
- Outputs that must match: rax at the return type's width, and the
  callee-saved registers and rsp must be restored.
- Constant data after the last instruction is part of the code blob and
  loaded with it, so rip-relative reads of it are concrete.

Loops are unrolled by symbolic execution, a few iterations deeper each round
(`BOUNDS`). When every path of the reference finishes within the bound (a loop
with a fixed trip count, or one bounded by the input's bit width), nothing was
left out and the result is a full proof. Otherwise the result is `bounded`:
proven for every input on which the reference runs at most `bound` loop
iterations, and untested by the proof beyond that. The candidate is explored
only on those inputs, deep enough to finish on all of them, or the result is
unknown.

Results are `equivalent`, `bounded` (with the bound), `not_equivalent` (with a
counterexample that has been replayed on the real CPU), or `unknown`. Anything
outside what the model can soundly decide is `unknown`, never `equivalent`:
memory accesses other than the stack and reads of the function's own
constants, calls and indirect jumps, instructions
with architecturally undefined results, path explosion, lifting failures and
timeouts.

Proofs are relative to VEX's x86 semantics. Every candidate has also passed
differential testing on hardware, and counterexamples are cross-checked there.
"""

from __future__ import annotations

import asyncio
import logging
import multiprocessing
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from concurrent.futures.process import BrokenProcessPool
from typing import Literal

from iced_x86 import FlowControl, InstructionInfoFactory, Mnemonic, OpAccess, Register
from pydantic import BaseModel

from . import harness
from .isa import reachable
from .targets import ARG_REGS, Target, bit_width, is_signed

Status = Literal["equivalent", "bounded", "not_equivalent", "unknown"]

LOAD_ADDR = 0x400000
STACK_TOP = 0x7FFF0000
RETURN_SENTINEL = 0x5E7700
SOLVER_TIMEOUT_MS = 20_000
# Loop iterations explored, deeper each round while time allows. 64 covers any
# loop bounded by the bits of a 64-bit argument.
BOUNDS = (1, 4, 16, 64)
MAX_PATHS = 1024  # live paths at once; more is path explosion, given up as unknown
MAX_BLOCKS = 20_000  # safety stop for symbolic execution

GPRS = ["rax", "rbx", "rcx", "rdx", "rsi", "rdi", "rbp", "r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15"]
CALLEE_SAVED = ["rbx", "rbp", "r12", "r13", "r14", "r15"]

# Results architecturally undefined for some inputs (destination of bsf/bsr
# when the source is zero): VEX picks one behaviour, hardware may differ.
_UNDEFINED_RESULT = {Mnemonic.BSF, Mnemonic.BSR}


class VerifyResult(BaseModel):
    status: Status
    reason: str = ""
    bound: int | None = None  # bounded: proven for inputs taking at most this many loop iterations
    counterexample: dict[str, int] | None = None  # typed argument values
    registers: dict[str, int] | None = None  # full register values of the counterexample
    elapsed_ms: float = 0.0


_READS = (OpAccess.READ, OpAccess.COND_READ)


def unsupported(code: bytes) -> str | None:
    """Why `code` is outside what the verifier can soundly decide, or None."""
    end = len(code)
    succ: dict[int, list[int]] = {}
    info = InstructionInfoFactory()
    insns = reachable(code)
    if any(b.ip < a.next_ip for a, b in zip(insns, insns[1:], strict=False)):
        return "branches into the middle of an instruction"
    for insn in insns:
        if insn.mnemonic in _UNDEFINED_RESULT:
            return "uses bsf/bsr, whose result is undefined for zero input"
        flow = insn.flow_control
        if flow in (FlowControl.INDIRECT_BRANCH, FlowControl.INDIRECT_CALL, FlowControl.CALL):
            return "contains a call or indirect jump"
        nxt = [] if flow in (FlowControl.UNCONDITIONAL_BRANCH, FlowControl.RETURN) else [insn.next_ip]
        if flow in (FlowControl.UNCONDITIONAL_BRANCH, FlowControl.CONDITIONAL_BRANCH):
            target = insn.near_branch_target
            if target >= end:
                return "branches outside the function"
            nxt.append(target)
        succ[insn.ip] = [t for t in nxt if t < end]
        for mem in info.info(insn).used_memory():
            if mem.base == Register.RSP and mem.index == Register.NONE:
                continue
            own = insn.is_ip_rel_memory_operand and 0 <= insn.ip_rel_memory_address < end
            if own and mem.access in _READS:
                continue  # the function's own constants, loaded with the code
            return "accesses memory other than the stack and its own constants"
    return None


def _graph(code: bytes) -> dict[int, list[int]]:
    """Instruction offset -> offsets it can continue to."""
    succ: dict[int, list[int]] = {}
    for insn in reachable(code):
        flow = insn.flow_control
        nxt = [] if flow in (FlowControl.UNCONDITIONAL_BRANCH, FlowControl.RETURN) else [insn.next_ip]
        if flow in (FlowControl.UNCONDITIONAL_BRANCH, FlowControl.CONDITIONAL_BRANCH):
            nxt.append(insn.near_branch_target)
        succ[insn.ip] = [t for t in nxt if t < len(code)]
    return succ


def loop_heads(code: bytes) -> set[int]:
    """Offsets of the instructions loops jump back to (targets of DFS back
    edges). A backward jump alone is not a loop: gcc often jumps back to a
    shared tail block."""
    succ = _graph(code)
    heads: set[int] = set()
    state: dict[int, int] = {}  # 1 = on the DFS stack, 2 = done
    stack = [(0, iter(succ.get(0, [])))]
    state[0] = 1
    while stack:
        node, it = stack[-1]
        nxt = next(it, None)
        if nxt is None:
            state[node] = 2
            stack.pop()
        elif state.get(nxt) == 1:
            heads.add(nxt)
        elif nxt not in state:
            state[nxt] = 1
            stack.append((nxt, iter(succ[nxt])))
    return heads


def iterations_covered(passes: int, loops: int) -> int:
    """Loop iterations every path within `passes` passes through loop heads is
    guaranteed to cover. A loop can pass its head once more than it iterates
    (the final test), and an inner loop once more per entry, so with several
    loops the count is halved to stay a guarantee."""
    return max(passes - 1, 0) if loops <= 1 else max((passes - loops) // 2, 0)


class _Unknown(Exception):
    pass


def _explore(code: bytes, regs0: dict, max_passes: int, domain, deadline: float):
    """Run `code` symbolically. Returns (finished, cut): the paths that returned,
    and those stopped after passing loop heads more than `max_passes` times.
    `domain` (a constraint or None) restricts the inputs explored."""
    import angr
    from angr import claripy

    proj = angr.load_shellcode(code, arch="amd64", load_address=LOAD_ADDR)
    proj.hook(RETURN_SENTINEL, angr.SIM_PROCEDURES["stubs"]["PathTerminator"]())
    state = proj.factory.blank_state(
        addr=LOAD_ADDR,
        add_options={
            angr.options.SYMBOL_FILL_UNCONSTRAINED_MEMORY,
            angr.options.SYMBOL_FILL_UNCONSTRAINED_REGISTERS,
        },
    )
    for r in GPRS:
        setattr(state.regs, r, regs0[r])
    state.regs.rsp = claripy.BVV(STACK_TOP, 64)
    state.memory.store(STACK_TOP, claripy.BVV(RETURN_SENTINEL, 64), endness="Iend_LE")
    if domain is not None:
        state.solver.add(domain)
    state.globals["passes"] = 0

    heads = {LOAD_ADDR + h for h in loop_heads(code)}
    in_block: dict[int, int] = {}  # block address -> loop heads it contains

    def heads_in(addr: int) -> int:
        if addr not in in_block:
            in_block[addr] = sum(a in heads for a in proj.factory.block(addr).instruction_addrs)
        return in_block[addr]

    simgr = proj.factory.simgr(state)
    simgr.stashes["cut"] = []
    if heads_in(LOAD_ADDR):
        state.globals["passes"] = heads_in(LOAD_ADDR)
    for _ in range(MAX_BLOCKS):
        if not simgr.active:
            break
        if time.monotonic() > deadline:
            raise _Unknown("timed out exploring loop paths")
        simgr.step()
        if simgr.errored:
            raise _Unknown(f"symbolic execution failed: {simgr.errored[0].error}")
        if simgr.unconstrained:
            raise _Unknown("control flow escapes (return address or jump target is not fixed)")
        for st in simgr.active:
            if heads and LOAD_ADDR <= st.addr < LOAD_ADDR + len(code):
                st.globals["passes"] += heads_in(st.addr)
        if heads:
            simgr.move("active", "cut", lambda st: st.globals["passes"] > max_passes)
        if len(simgr.active) > MAX_PATHS:
            raise _Unknown(f"more than {MAX_PATHS} paths (a branch inside a loop)")
    else:
        raise _Unknown("did not finish within the step limit")
    done = simgr.deadended
    if any(st.addr != RETURN_SENTINEL for st in done):
        raise _Unknown("a path does not return to the caller")
    return done, simgr.stashes["cut"]


def _preconditions(target: Target, regs0: dict) -> list:
    from angr import claripy

    pre = []
    for i, t in enumerate(target.args):
        w, reg = bit_width(t), regs0[ARG_REGS[i]]
        if w < 32:
            ext = claripy.SignExt if is_signed(t) else claripy.ZeroExt
            pre.append(reg[31:0] == ext(32 - w, reg[w - 1 : 0]))
    return pre


def check_sync(
    target: Target, reference: bytes, candidate: bytes, timeout_ms: int = SOLVER_TIMEOUT_MS
) -> VerifyResult:
    """Decide equivalence in this process (CPU-bound; see `Verifier` for a pool).
    Loops are explored to each depth in `BOUNDS` in turn; the deepest round
    that finishes in time gives the result."""
    from angr import claripy

    t0 = time.perf_counter()
    deadline = time.monotonic() + timeout_ms / 1000

    def done(status: Status, reason: str = "", **kw) -> VerifyResult:
        return VerifyResult(status=status, reason=reason, elapsed_ms=(time.perf_counter() - t0) * 1000, **kw)

    for label, code in (("reference", reference), ("candidate", candidate)):
        if why := unsupported(code):
            return done("unknown", f"{label} {why}")

    regs0 = {r: claripy.BVS(f"init_{r}", 64, explicit_name=True) for r in GPRS}
    pre = _preconditions(target, regs0)
    loops = len(loop_heads(reference))
    best: VerifyResult | None = None
    for bound in BOUNDS:
        passes = bound + 1 if loops <= 1 else 2 * bound + loops  # the inverse of iterations_covered
        try:
            args = (target, reference, candidate, regs0, pre, passes, deadline)
            r = _in_child(_check_within, args, deadline)
        except _Unknown as e:
            if best is None:
                return done("unknown", str(e))
            best.reason += f"; deeper: {e}"
            return best.model_copy(update={"elapsed_ms": (time.perf_counter() - t0) * 1000})
        if r is None:
            return done(
                "equivalent",
                f"loops fully unrolled: every path returns within {bound} iterations" if loops else "",
            )
        if isinstance(r, VerifyResult):
            return r.model_copy(update={"elapsed_ms": (time.perf_counter() - t0) * 1000})
        covered = iterations_covered(passes, loops)
        best = done(
            "bounded",
            f"proven for every input the -O3 code finishes in {covered} loop "
            f"{'iteration' if covered == 1 else 'iterations'} or fewer",
            bound=covered,
        )
    assert best is not None
    return best


def _in_child(fn, args, deadline: float):
    """Run one round in a forked process, killed at the deadline: Z3 and angr
    don't always notice their own timeouts, and a round that overruns must
    not take the rounds before it down with it."""
    ctx = multiprocessing.get_context("fork")
    recv, send = ctx.Pipe(duplex=False)

    def run() -> None:
        try:
            send.send(("ok", fn(*args)))
        except _Unknown as e:
            send.send(("unknown", str(e)))
        except Exception as e:  # noqa: BLE001 - any failure is an unknown, reported
            send.send(("unknown", f"verifier error: {type(e).__name__}: {e}"))

    proc = ctx.Process(target=run)
    proc.start()
    send.close()
    try:
        if recv.poll(max(deadline - time.monotonic(), 0)):
            kind, value = recv.recv()
        else:
            kind, value = "unknown", "timed out"
    except EOFError:
        kind, value = "unknown", "the verifier process died"
    finally:
        if proc.is_alive():
            proc.kill()
        proc.join()
    if kind == "unknown":
        raise _Unknown(value)
    return value


def _check_within(target, reference, candidate, regs0, pre, passes, deadline):
    """None: proven for every input. False: proven where the reference finishes
    within `passes`. A VerifyResult: a counterexample (or an unknown from it)."""
    from angr import claripy

    ref_done, ref_cut = _explore(reference, regs0, passes, None, deadline)
    # The candidate only on the inputs the reference finished on, and deep
    # enough to finish on all of them.
    domain = None
    if ref_cut:
        domain = claripy.Not(claripy.Or(*[claripy.And(*st.solver.constraints) for st in ref_cut]))
    cand_done, cand_cut = _explore(candidate, regs0, 4 * passes + 64, domain, deadline)
    for st in cand_cut:
        s = claripy.Solver(timeout=_remaining_ms(deadline))
        s.add(pre)
        s.add(st.solver.constraints)
        try:
            if s.satisfiable():
                raise _Unknown("the candidate loops longer than the bound allows on some inputs")
        except claripy.ClaripySolverInterruptError as e:
            raise _Unknown("solver timed out") from e

    w = bit_width(target.ret)
    for rs in ref_done:
        cases = []
        for cs in cand_done:
            differs = [rs.regs.rax[w - 1 : 0] != cs.regs.rax[w - 1 : 0]]
            differs += [getattr(cs.regs, r) != regs0[r] for r in CALLEE_SAVED]
            differs.append(cs.regs.rsp != STACK_TOP + 8)
            cases.append(claripy.And(*cs.solver.constraints, claripy.Or(*differs)))
        s = claripy.Solver(timeout=_remaining_ms(deadline))
        s.add(pre)
        s.add(rs.solver.constraints)
        s.add(claripy.Or(*cases) if cases else claripy.true())
        try:
            sat = s.satisfiable()
        except claripy.ClaripySolverInterruptError as e:
            raise _Unknown("solver timed out") from e
        if not sat:
            continue
        regs = {r: s.eval(regs0[r], 1)[0] for r in GPRS}
        return _confirm_on_hardware(target, reference, candidate, regs)
    return False if ref_cut else None


def _remaining_ms(deadline: float) -> int:
    left = int((deadline - time.monotonic()) * 1000)
    if left <= 0:
        raise _Unknown("timed out")
    return left


def _confirm_on_hardware(target, reference, candidate, regs) -> VerifyResult:
    """Replay an SMT counterexample on the CPU. A counterexample the hardware
    does not reproduce means the semantic model and the CPU disagree, so the
    result is unknown rather than a rejection based on the model alone."""
    import oqed_harness

    def done(status: Status, reason: str, **kw) -> VerifyResult:
        return VerifyResult(status=status, reason=reason, **kw)  # the caller fills in elapsed_ms

    names = [chr(ord("a") + i) for i in range(len(target.args))]
    args = [regs[ARG_REGS[i]] for i in range(len(target.args))]
    typed = {n: harness._wrap(v, t) for n, v, t in zip(names, args, target.args, strict=True)}
    ref = oqed_harness.execute(reference, [args])
    cand = oqed_harness.execute(candidate, [args])
    shown = {ARG_REGS[i]: regs[ARG_REGS[i]] for i in range(len(target.args))}
    upper = [ARG_REGS[i] for i, t in enumerate(target.args) if bit_width(t) < 64 and regs[ARG_REGS[i]] >> 32]
    note = f" (with nonzero undefined upper bits in {', '.join(upper)})" if upper else ""
    if cand.status != "ok":
        return done("not_equivalent", f"crashes ({cand.status})", counterexample=typed, registers=shown)
    if cand.clobbered[0]:
        return done(
            "not_equivalent",
            f"does not preserve {', '.join(cand.clobbered[0])}",
            counterexample=typed,
            registers=shown,
        )
    r, c = harness.ret_value(ref.outputs[0], target.ret), harness.ret_value(cand.outputs[0], target.ret)
    if r != c:
        return done(
            "not_equivalent", f"returns {c}, expected {r}{note}", counterexample=typed, registers=shown
        )
    # The harness fixes the non-argument registers, so the SMT model's choice
    # for them (e.g. a garbage register the candidate reads) is not replayed.
    return done(
        "unknown",
        "SMT found a difference the hardware replay did not reproduce "
        "(possibly depends on non-argument registers)",
        counterexample=typed,
        registers=shown,
    )


def _worker_init() -> None:
    for name in ("angr", "cle", "pyvex", "claripy"):
        logging.getLogger(name).setLevel(logging.ERROR)


class Verifier:
    """Process pool for verification with a wall-clock timeout per check."""

    def __init__(self, workers: int = 4, timeout_s: float = 60.0):
        self.workers, self.timeout_s = workers, timeout_s
        self._lock = threading.Lock()
        self._pool = self._new_pool()

    def _new_pool(self) -> ProcessPoolExecutor:
        # spawn: the orchestrator is multithreaded, so forking it is unsafe.
        ctx = multiprocessing.get_context("spawn")
        return ProcessPoolExecutor(self.workers, mp_context=ctx, initializer=_worker_init)

    def _restart(self, broken: ProcessPoolExecutor) -> None:
        # A check that ignores its timeout keeps a worker busy forever; the
        # executor has no public way to kill workers, so terminate them. That
        # breaks every other check running in the pool too; those see
        # BrokenProcessPool and retry on the new pool. Only the first caller
        # for a given pool replaces it.
        with self._lock:
            if self._pool is not broken:
                return
            for p in list(getattr(broken, "_processes", {}).values()):
                p.kill()
            broken.shutdown(wait=False, cancel_futures=True)
            self._pool = self._new_pool()

    def check(self, target: Target, reference: bytes, candidate: bytes) -> VerifyResult:
        for _ in range(3):
            pool = self._pool
            try:
                fut = pool.submit(check_sync, target, reference, candidate, int(self.timeout_s * 1000 * 0.6))
                return fut.result(timeout=self.timeout_s)
            except FutureTimeout:
                self._restart(pool)
                return VerifyResult(
                    status="unknown", reason="verification timed out", elapsed_ms=self.timeout_s * 1000
                )
            except BrokenProcessPool:
                self._restart(pool)  # killed alongside another check that timed out
        return VerifyResult(status="unknown", reason="verifier workers kept crashing", elapsed_ms=0.0)

    async def check_async(self, target: Target, reference: bytes, candidate: bytes) -> VerifyResult:
        return await asyncio.to_thread(self.check, target, reference, candidate)

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
