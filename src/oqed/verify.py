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
- Buffer arguments point to fixed addresses whose contents are one symbolic
  value shared by both runs; a length argument is symbolic, from 0 to
  `harness.MAX_ELEMS` elements (what the harness tests). Buffers don't
  overlap. Every byte within each buffer's length must match afterwards,
  and every memory access the candidate makes must stay inside the stack,
  its own constants (reads) or its buffers, for every input.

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
from .targets import ARG_REGS, Buffer, Target, bit_width, buffer, is_signed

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
BUF_BASE = 0x1000_0000  # where buffer arguments point, one per BUF_STRIDE
BUF_STRIDE = 0x100_0000
STACK_SLACK = 4096  # bytes below the entry rsp the code may use (its frame, the red zone)

GPRS = ["rax", "rbx", "rcx", "rdx", "rsi", "rdi", "rbp", "r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15"]
CALLEE_SAVED = ["rbx", "rbp", "r12", "r13", "r14", "r15"]

# Results architecturally undefined for some inputs (destination of bsf/bsr
# when the source is zero): VEX picks one behaviour, hardware may differ.
_UNDEFINED_RESULT = {Mnemonic.BSF, Mnemonic.BSR}


class VerifyResult(BaseModel):
    status: Status
    reason: str = ""
    bound: int | None = None  # bounded: proven for inputs taking at most this many loop iterations
    counterexample: dict[str, int | str] | None = None  # typed argument values; buffers as in harness
    registers: dict[str, int] | None = None  # full register values of the counterexample
    elapsed_ms: float = 0.0


_READS = (OpAccess.READ, OpAccess.COND_READ)


def unsupported(code: bytes, memory: bool = False) -> str | None:
    """Why `code` is outside what the verifier can soundly decide, or None.
    With `memory` (a function that takes buffers) any memory access is
    allowed here: the proof checks where each one lands."""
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
            if memory:
                continue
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


def _check_concretization(st) -> None:
    """A symbolic address angr would narrow to fewer values than it can take
    would make the proof cover only some inputs: give up instead."""
    expr, res = st.inspect.address_concretization_expr, st.inspect.address_concretization_result
    if res is not None and expr.symbolic and len(st.solver.eval_upto(expr, len(res) + 1)) > len(res):
        raise _Unknown("an address with too many possible values to explore")


def _recorder(kind: str):
    def record(st) -> None:
        addr = getattr(st.inspect, f"mem_{kind}_address")
        size = getattr(st.inspect, f"mem_{kind}_length")
        if size is None:
            size = len(getattr(st.inspect, f"mem_{kind}_expr")) // 8
        elif not isinstance(size, int):
            if size.symbolic:
                raise _Unknown("a memory access of symbolic size")
            size = st.solver.eval(size)
        st.globals["accesses"] = (*st.globals["accesses"], (kind, addr, size))

    return record


def _explore(code: bytes, regs0: dict, max_passes: int, domain, deadline: float, mem0: dict | None = None):
    """Run `code` symbolically. Returns (finished, cut): the paths that returned,
    and those stopped after passing loop heads more than `max_passes` times.
    `domain` (a constraint or None) restricts the inputs explored. `mem0`
    (address -> contents) is stored before the call, and then every memory
    access is recorded in the state's `globals["accesses"]`."""
    import angr
    from angr import claripy
    from angr.concretization_strategies import SimConcretizationStrategyRange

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
    if mem0 is not None:
        # Every address a symbolic index can reach, not a few samples: loads
        # and stores become exact case splits over a buffer-sized range.
        state.options.add(angr.options.SYMBOLIC_WRITE_ADDRESSES)
        span = 2 * harness.MAX_ELEMS * 8  # twice the largest buffer; wider is unknown
        state.memory.read_strategies = [SimConcretizationStrategyRange(span)]
        state.memory.write_strategies = [SimConcretizationStrategyRange(span)]
        for addr, contents in mem0.items():
            state.memory.store(addr, contents)
        state.globals["accesses"] = ()
        state.inspect.b("mem_read", when=angr.BP_BEFORE, action=_recorder("read"))
        state.inspect.b("mem_write", when=angr.BP_BEFORE, action=_recorder("write"))
        state.inspect.b("address_concretization", when=angr.BP_AFTER, action=_check_concretization)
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
    lengths = {b.count_arg for a in target.args if (b := buffer(a)) and b.count_arg is not None}
    for i, t in enumerate(target.args):
        if buffer(t):
            continue
        w, reg = bit_width(t), regs0[ARG_REGS[i]]
        if w < 32:
            ext = claripy.SignExt if is_signed(t) else claripy.ZeroExt
            pre.append(reg[31:0] == ext(32 - w, reg[w - 1 : 0]))
        if i in lengths:  # unsigned compare: a negative length is out of range too
            pre.append(claripy.ULE(reg[w - 1 : 0], harness.MAX_ELEMS))
    return pre


def _buffers(target: Target) -> list[tuple[int, int, Buffer, int]]:
    """(argument index, address, buffer, capacity in bytes) per buffer argument."""
    out = []
    for i, a in enumerate(target.args):
        if b := buffer(a):
            cap = (b.count if b.count is not None else harness.MAX_ELEMS) * b.elem_bytes
            out.append((i, BUF_BASE + len(out) * BUF_STRIDE, b, cap))
    return out


def _nbytes(target: Target, b: Buffer, regs0: dict):
    """A buffer's length in bytes, as a 64-bit expression."""
    from angr import claripy

    if b.count is not None:
        return claripy.BVV(b.count * b.elem_bytes, 64)
    w, reg = bit_width(target.args[b.count_arg]), regs0[ARG_REGS[b.count_arg]]
    n = reg if w == 64 else claripy.ZeroExt(64 - w, reg[w - 1 : 0])
    return n * b.elem_bytes


def _out_of_bounds(target: Target, st, regs0: dict, code_len: int):
    """Whether some memory access of path `st` can land outside the stack,
    the code's own constants (reads only) and the buffers."""
    from angr import claripy

    regions = [(claripy.BVV(STACK_TOP - STACK_SLACK, 64), claripy.BVV(STACK_TOP + 8, 64), True)]
    regions.append((claripy.BVV(LOAD_ADDR, 64), claripy.BVV(LOAD_ADDR + code_len, 64), False))
    for _, addr, b, _ in _buffers(target):
        lo = claripy.BVV(addr, 64)
        regions.append((lo, lo + _nbytes(target, b, regs0), True))
    outside = []
    for kind, a, size in st.globals["accesses"]:
        inside = [
            claripy.And(claripy.UGE(a, lo), claripy.ULE(a + size, hi))
            for lo, hi, writable in regions
            if writable or kind == "read"
        ]
        outside.append(claripy.Not(claripy.Or(*inside)))
    return claripy.Or(*outside) if outside else claripy.false()


def _memory_differs(target: Target, rs, cs, regs0: dict) -> list:
    """Per buffer: some byte within its length differs after the two runs."""
    from angr import claripy

    out = []
    for _, addr, b, cap in _buffers(target):
        r = rs.memory.load(addr, cap, inspect=False, disable_actions=True)
        c = cs.memory.load(addr, cap, inspect=False, disable_actions=True)
        if b.count is not None:
            out.append(r != c)
            continue
        n = _nbytes(target, b, regs0)
        # The first byte in memory is the most significant of the loaded value.
        out += [
            claripy.And(
                claripy.ULT(j, n),
                r[(cap - j) * 8 - 1 : (cap - j - 1) * 8] != c[(cap - j) * 8 - 1 : (cap - j - 1) * 8],
            )
            for j in range(cap)
        ]
    return out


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
        if why := unsupported(code, target.has_memory):
            return done("unknown", f"{label} {why}")

    regs0 = {r: claripy.BVS(f"init_{r}", 64, explicit_name=True) for r in GPRS}
    mem0 = None
    if target.has_memory:
        mem0 = {}
        for i, addr, _, cap in _buffers(target):
            regs0[ARG_REGS[i]] = claripy.BVV(addr, 64)
            mem0[addr] = claripy.BVS(f"buf_{chr(ord('a') + i)}", cap * 8, explicit_name=True)
    pre = _preconditions(target, regs0)
    loops = len(loop_heads(reference))
    best: VerifyResult | None = None
    for bound in BOUNDS:
        passes = bound + 1 if loops <= 1 else 2 * bound + loops  # the inverse of iterations_covered
        try:
            args = (target, reference, candidate, regs0, pre, passes, deadline, mem0)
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


def _check_within(target, reference, candidate, regs0, pre, passes, deadline, mem0=None):
    """None: proven for every input. False: proven where the reference finishes
    within `passes`. A VerifyResult: a counterexample (or an unknown from it)."""
    from angr import claripy

    # With buffers, lengths are explored only up to their bound.
    valid = claripy.And(*pre) if mem0 is not None and pre else None
    ref_done, ref_cut = _explore(reference, regs0, passes, valid, deadline, mem0)
    # The candidate only on the inputs the reference finished on, and deep
    # enough to finish on all of them.
    domain = valid
    if ref_cut:
        finished = claripy.Not(claripy.Or(*[claripy.And(*st.solver.constraints) for st in ref_cut]))
        domain = finished if valid is None else claripy.And(valid, finished)
    cand_done, cand_cut = _explore(candidate, regs0, 4 * passes + 64, domain, deadline, mem0)
    for st in cand_cut:
        s = claripy.Solver(timeout=_remaining_ms(deadline))
        s.add(pre)
        s.add(st.solver.constraints)
        try:
            if s.satisfiable():
                raise _Unknown("the candidate loops longer than the bound allows on some inputs")
        except claripy.ClaripySolverInterruptError as e:
            raise _Unknown("solver timed out") from e

    w = None if target.ret == "void" else bit_width(target.ret)
    for rs in ref_done:
        cases = []
        for cs in cand_done:
            differs = [] if w is None else [rs.regs.rax[w - 1 : 0] != cs.regs.rax[w - 1 : 0]]
            differs += [getattr(cs.regs, r) != regs0[r] for r in CALLEE_SAVED]
            differs.append(cs.regs.rsp != STACK_TOP + 8)
            if mem0 is not None:
                differs += _memory_differs(target, rs, cs, regs0)
                differs.append(_out_of_bounds(target, cs, regs0, len(candidate)))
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
        if mem0 is not None:
            contents = {addr: s.eval(bv, 1)[0].to_bytes(len(bv) // 8, "big") for addr, bv in mem0.items()}
            return _confirm_memory_on_hardware(target, reference, candidate, regs, contents)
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


def _confirm_memory_on_hardware(target, reference, candidate, regs, contents) -> VerifyResult:
    """`_confirm_on_hardware` for buffer arguments: the counterexample's
    lengths and buffer contents go into the harness's arena."""
    import random

    import oqed_harness

    lay = harness._Layout(target)
    typed, junk, given = [], [], {}
    for i, t in enumerate(target.args):
        v = regs[ARG_REGS[i]]
        b = buffer(t)
        typed.append(0 if b else harness._wrap(v, t))
        junk.append(0 if b or bit_width(t) == 64 else v >> 32)
    for i, addr, b, _ in _buffers(target):
        count = b.count if b.count is not None else typed[b.count_arg]
        given[i] = contents[addr][: count * b.elem_bytes]
    case = harness.memory_case(target, lay, typed, given, junk, random.Random(0))
    names = [chr(ord("a") + i) for i in range(len(target.args))]
    shown = dict(zip(names, case.shown, strict=True))

    def done(status: Status, reason: str) -> VerifyResult:
        return VerifyResult(status=status, reason=reason, counterexample=shown)

    ref = oqed_harness.execute(reference, [case.regs], guard=lay.guard, images=case.image)
    cand = oqed_harness.execute(candidate, [case.regs], guard=lay.guard, images=case.image)
    if ref.status != "ok":
        return done("unknown", f"the reference fails on the SMT counterexample ({ref.status})")
    if cand.status != "ok":
        return done("not_equivalent", f"crashes ({cand.status})")
    if cand.clobbered[0]:
        return done("not_equivalent", f"does not preserve {', '.join(cand.clobbered[0])}")
    if target.ret != "void":
        r, c = harness.ret_value(ref.outputs[0], target.ret), harness.ret_value(cand.outputs[0], target.ret)
        if r != c:
            return done("not_equivalent", f"returns {c}, expected {r}")
    if diff := harness._memory_diff(target, lay, case, ref.memory, cand.memory):
        where, expected, got = diff
        return done("not_equivalent", f"{where} is {got}, expected {expected}")
    return done(
        "unknown",
        "SMT found a difference the hardware replay did not reproduce (an access outside the "
        "buffers that did not crash, or a dependence on non-argument registers)",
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
