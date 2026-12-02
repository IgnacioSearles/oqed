"""Differential testing and timing on top of the Rust harness (`oqed_harness`).

Inputs follow the System V ABI as compilers actually rely on it: an argument
narrower than 64 bits only defines its low 32 bits (narrow types are sign- or
zero-extended to 32 by the caller, clang depends on this), and the upper 32
bits are undefined. We fill them with junk so candidates that read them fail.
Return values are compared only at the return type's width.
"""

from __future__ import annotations

import itertools
import math
import os
import random
import re
import statistics

import oqed_harness
from pydantic import BaseModel

from .events import Cycles
from .targets import ARG_REGS, Buffer, IntType, Target, bit_width, buffer, is_signed
from .toolchain import assemble

MAX_INPUTS = 60_000
_MASK64 = (1 << 64) - 1


def _wrap(v: int, t: IntType) -> int:
    """Interpret `v` as a value of type `t`."""
    w = bit_width(t)
    v &= (1 << w) - 1
    if is_signed(t) and v >> (w - 1):
        v -= 1 << w
    return v


def edge_values(t: IntType) -> list[int]:
    w = bit_width(t)
    lo, hi = (-(1 << (w - 1)), (1 << (w - 1)) - 1) if is_signed(t) else (0, (1 << w) - 1)
    vals = {0, 1, 2, 3, lo, lo + 1, hi, hi - 1, 0x55555555, 0xAAAAAAAA, 0x7F, 0x80, 0xFF, 0x100}
    vals |= {0x7FFF, 0x8000, 0xFFFF, 0x10000, -0x8000, -0x8001, -0x81, -0x80}
    for k in range(w):
        p = 1 << k
        vals |= {p, p - 1, p + 1, -p, -p - 1, -p + 1}
    return sorted({_wrap(v, t) for v in vals})


def to_register(v: int, t: IntType, junk: int) -> int:
    """Register contents for an argument of type `t` with value `v`; `junk`
    supplies the undefined upper 32 bits for types narrower than 64."""
    w = bit_width(t)
    if w == 64:
        return v & _MASK64
    low32 = _wrap(v, "i32" if is_signed(t) else "u32") & 0xFFFFFFFF
    return ((junk & 0xFFFFFFFF) << 32) | low32


def ret_value(rax: int, t: IntType) -> int:
    return _wrap(rax, t)


def _nth_combo(edges: list[list[int]], i: int) -> tuple[int, ...]:
    """Element `i` of itertools.product(*edges)."""
    out = []
    for vals in reversed(edges):
        i, k = divmod(i, len(vals))
        out.append(vals[k])
    return tuple(reversed(out))


def make_inputs(target: Target, n_random: int = 4000, seed: int = 0) -> list[tuple[int, ...]]:
    """Typed argument tuples: edge-case combinations plus random values."""
    rng = random.Random(seed)
    edges = [edge_values(t) for t in target.args]
    total = math.prod(map(len, edges))
    if total <= MAX_INPUTS - n_random:
        combos = list(itertools.product(*edges))
    else:
        # Index into the product without building it (four 32-bit arguments
        # have ~10^8 combinations); sampling a range draws the same indices
        # as sampling the list would.
        combos = [_nth_combo(edges, i) for i in rng.sample(range(total), MAX_INPUTS - n_random)]
    rand = [tuple(_wrap(rng.getrandbits(bit_width(t)), t) for t in target.args) for _ in range(n_random)]
    return combos + rand


class Counterexample(BaseModel):
    # Typed argument values, named a, b, c, ...; a buffer argument shows its
    # first elements, e.g. "u8[5]: 3 0 255 7 1".
    args: dict[str, int | str]
    expected: int | None  # None: the call returned nothing to compare
    got: int | None
    # Set when the mismatch only occurs with nonzero upper register bits,
    # which the ABI leaves undefined.
    needs_upper_bits: bool = False
    # For a memory mismatch: the first element that differs, e.g. "a[3]"
    # (expected and got are then its values), or "memory outside the buffers".
    where: str | None = None


class TestResult(BaseModel):
    passed: bool
    reason: str = ""
    counterexample: Counterexample | None = None
    inputs_tested: int = 0


def _arg_names(target: Target) -> list[str]:
    return [chr(ord("a") + i) for i in range(len(target.args))]


# Memory inputs. Each buffer gets its own data pages, the buffer at their
# very end and a guard page after it, so a read or write past the end
# crashes; the bytes before it are random, so code that reads them gets a
# different result. Pointers are addresses in the arena (oqed_harness.ARENA_BASE).

PAGE = oqed_harness.PAGE
MEM_INPUTS = 600
MAX_ELEMS = 256  # elements in a buffer whose length is an argument
LENGTH_EDGES = [0, 1, 2, 3, 4, 5, 7, 8, 9, 15, 16, 17, 31, 32, 33, 63, 64, 65, 127, 128, 255, 256]


class _Layout:
    """Where each buffer argument lives in the arena."""

    def __init__(self, target: Target):
        self.guard: list[bool] = []
        self.end: dict[int, int] = {}  # argument index -> arena offset just past its data pages
        for i, a in enumerate(target.args):
            if (b := buffer(a)) is None:
                continue
            most = (b.count if b.count is not None else MAX_ELEMS) * b.elem_bytes
            pages = max(1, -(-most // PAGE))
            self.guard += [False] * pages + [True]
            self.end[i] = (len(self.guard) - 1) * PAGE

    @property
    def size(self) -> int:
        return len(self.guard) * PAGE


def _length_limit(target: Target, idx: int) -> int:
    """The largest value length argument `idx` may take."""
    t = target.args[idx]
    return min(MAX_ELEMS, (1 << (bit_width(t) - is_signed(t))) - 1)


def _fill(rng: random.Random, n: int, elem_bytes: int) -> bytes:
    """Buffer contents: random bytes, small element values, or mostly zeros."""
    mode = rng.random()
    if mode < 0.5:
        return rng.randbytes(n)
    if mode < 0.75:
        return b"".join(rng.randrange(16).to_bytes(elem_bytes, "little") for _ in range(n // elem_bytes))
    return bytes(rng.randrange(256) if rng.random() < 0.1 else 0 for _ in range(n))


class MemoryCase(BaseModel):
    shown: tuple[int | str, ...]  # typed values; buffers as in Counterexample.args
    counts: dict[int, int]  # buffer argument index -> elements
    regs: list[int]  # with junk in the undefined upper bits
    clean: list[int]  # the same with those bits zero
    image: bytes


def memory_case(
    target: Target,
    lay: _Layout,
    typed: list[int],
    contents: dict[int, bytes],
    junk: list[int],
    rng: random.Random,
) -> MemoryCase:
    """One input from given values: `typed` holds the integer arguments (any
    value at a buffer's position), `contents` each buffer's bytes (exactly its
    length), `junk` the undefined upper bits per argument. The bytes ahead of
    each buffer come from `rng`."""
    image = bytearray(lay.size)
    regs, clean, shown, counts = [], [], [], {}
    for i, t in enumerate(target.args):
        if (b := buffer(t)) is None:
            regs.append(to_register(typed[i], t, junk[i]))
            clean.append(to_register(typed[i], t, 0))
            shown.append(typed[i])
            continue
        count = b.count if b.count is not None else typed[b.count_arg]
        nbytes = count * b.elem_bytes
        end = lay.end[i]
        start = end - nbytes
        # Random bytes from the start of this buffer's data pages up to the buffer.
        first = max((e for j, e in lay.end.items() if j < i), default=-PAGE) + PAGE
        image[first:start] = rng.randbytes(start - first)
        image[start:end] = contents[i]
        addr = oqed_harness.ARENA_BASE + start
        regs.append(addr)
        clean.append(addr)
        counts[i] = count
        elems = [
            _wrap(int.from_bytes(image[start + j : start + j + b.elem_bytes], "little"), b.elem)
            for j in range(0, min(nbytes, 8 * b.elem_bytes), b.elem_bytes)
        ]
        more = " ..." if count > 8 else ""
        shown.append(f"{b.elem}[{count}]: " + " ".join(map(str, elems)) + more if count else f"{b.elem}[0]")
    return MemoryCase(shown=tuple(shown), counts=counts, regs=regs, clean=clean, image=bytes(image))


def memory_inputs(target: Target, n: int = MEM_INPUTS, seed: int = 0) -> tuple[_Layout, list[MemoryCase]]:
    """Inputs for a target with buffer arguments: lengths cover the edges
    (0, 1, around powers of two) and random values up to MAX_ELEMS."""
    rng = random.Random(seed)
    lay = _Layout(target)
    sizes = {b.count_arg for a in target.args if (b := buffer(a)) and b.count_arg is not None}
    cases = []
    for k in range(n):
        typed: list[int] = []
        for i, t in enumerate(target.args):
            if buffer(t):
                typed.append(0)  # not an integer
            elif i in sizes:
                hi = _length_limit(target, i)
                edges = [e for e in LENGTH_EDGES if e <= hi]
                typed.append(edges[k] if k < len(edges) else rng.randrange(hi + 1))
            elif rng.random() < 0.25:
                typed.append(rng.choice(edge_values(t)))
            else:
                typed.append(_wrap(rng.getrandbits(bit_width(t)), t))
        contents, junk = {}, []
        for i, t in enumerate(target.args):
            junk.append(rng.getrandbits(32))
            if b := buffer(t):
                count = b.count if b.count is not None else typed[b.count_arg]
                contents[i] = _fill(rng, count * b.elem_bytes, b.elem_bytes)
        cases.append(memory_case(target, lay, typed, contents, junk, rng))
    return lay, cases


def _memory_diff(
    target: Target, lay: _Layout, case: MemoryCase, ref: bytes, cand: bytes
) -> tuple[str, int, int] | None:
    """The first difference in the arena after a call: (where, expected, got)."""
    if ref == cand:
        return None
    off = next(j for j in range(len(ref)) if ref[j] != cand[j])
    for i, count in case.counts.items():
        b = buffer(target.args[i])
        start = lay.end[i] - count * b.elem_bytes
        if start <= off < lay.end[i]:
            k = (off - start) // b.elem_bytes
            at = start + k * b.elem_bytes

            def elem(m: bytes, at: int = at, b: Buffer = b) -> int:
                return _wrap(int.from_bytes(m[at : at + b.elem_bytes], "little"), b.elem)

            return f"{chr(ord('a') + i)}[{k}]", elem(ref), elem(cand)
    return "memory outside the buffers", ref[off], cand[off]


def _run(
    code: bytes, regs: list[list[int]], guard: list[bool] | None = None, images: bytes | None = None
) -> oqed_harness.ExecResult:
    return oqed_harness.execute(code, regs, timeout_ms=2000, guard=guard, images=images)


class _Inputs(BaseModel):
    shown: list[tuple[int | str, ...]]  # typed values per input
    regs: list[list[int]]
    layout: _Layout | None = None  # with buffer arguments
    cases: list[MemoryCase] = []

    model_config = {"arbitrary_types_allowed": True}

    @property
    def arena(self) -> tuple[list[bool] | None, bytes | None]:
        if self.layout is None:
            return None, None
        return self.layout.guard, b"".join(c.image for c in self.cases)


def _inputs(target: Target, seed: int) -> _Inputs:
    """The test inputs: `make_inputs` for integers, `memory_inputs` with buffers."""
    if target.has_memory:
        lay, cases = memory_inputs(target, seed=seed)
        return _Inputs(shown=[c.shown for c in cases], regs=[c.regs for c in cases], layout=lay, cases=cases)
    rng = random.Random(seed ^ 0x9E3779B9)
    shown = make_inputs(target, seed=seed)
    regs = [
        [to_register(v, t, rng.getrandbits(32)) for v, t in zip(args, target.args, strict=True)]
        for args in shown
    ]
    return _Inputs(shown=shown, regs=regs)


def outcomes(target: Target, code: bytes, seed: int = 0) -> list[tuple[int | None, bytes]]:
    """What `code` does on the test inputs: per input, the return value (None
    for void) and the arena after the call if the call changed it (else
    empty). Raises when it doesn't run to completion on all of them."""
    inp = _inputs(target, seed)
    guard, images = inp.arena
    r = _run(code, inp.regs, guard, images)
    if r.status != "ok":
        raise RuntimeError(f"fails in the harness: {r.status}")
    size = inp.layout.size if inp.layout else 0
    out = []
    for i, rax in enumerate(r.outputs):
        after = r.memory[i * size : (i + 1) * size]
        before = inp.cases[i].image if inp.cases else b""
        written = after if after != before else b""
        out.append((None if target.ret == "void" else ret_value(rax, target.ret), written))
    return out


def difftest(target: Target, reference: bytes, candidate: bytes, seed: int = 0) -> TestResult:
    """Run reference and candidate on the same inputs and compare results:
    the return value at its type's width, and for buffer arguments every
    byte of memory after the call."""
    names = _arg_names(target)
    void = target.ret == "void"
    inp = _inputs(target, seed)
    shown, regs, lay, cases = inp.shown, inp.regs, inp.layout, inp.cases
    guard, images = inp.arena

    def ret(rax: int) -> int | None:
        return None if void else ret_value(rax, target.ret)

    def one(i: int) -> tuple[list[int], list[bool] | None, bytes | None]:
        """Input i with the undefined upper bits cleared, to run alone."""
        if cases:
            return cases[i].clean, guard, cases[i].image
        return [to_register(v, t, 0) for v, t in zip(shown[i], target.args, strict=True)], None, None

    def mem(r: oqed_harness.ExecResult, i: int) -> bytes:
        return r.memory[i * lay.size : (i + 1) * lay.size]

    ref = _run(reference, regs, guard, images)
    if ref.status != "ok":
        raise RuntimeError(f"reference failed in the harness: {ref.status}")
    cand = _run(candidate, regs, guard, images)

    def cex(i: int, got: int | None, expected: int | None = None, where: str | None = None) -> Counterexample:
        return Counterexample(
            args=dict(zip(names, shown[i], strict=True)),
            expected=ret(ref.outputs[i]) if where is None else expected,
            got=got,
            where=where,
        )

    if cand.status == "timeout":
        return TestResult(passed=False, reason="timed out", inputs_tested=cand.completed)
    if cand.status == "crashed":
        sig = {4: "SIGILL", 5: "SIGTRAP", 7: "SIGBUS", 8: "SIGFPE", 11: "SIGSEGV"}.get(cand.signal or 0)
        return TestResult(
            passed=False,
            reason=f"crashed ({sig or cand.signal or 'nonzero exit'})",
            counterexample=cex(cand.completed, None) if cand.completed < len(shown) else None,
            inputs_tested=cand.completed,
        )
    for i, (r, c, clob) in enumerate(zip(ref.outputs, cand.outputs, cand.clobbered, strict=False)):
        if clob:
            return TestResult(
                passed=False,
                reason=f"did not preserve {', '.join(clob)}",
                counterexample=cex(i, ret(c)),
                inputs_tested=i,
            )
        diff = _memory_diff(target, lay, cases[i], mem(ref, i), mem(cand, i)) if cases else None
        if ret(r) == ret(c) and diff is None:
            continue
        ce = cex(i, ret(c)) if diff is None else cex(i, diff[2], diff[1], diff[0])
        # Does it also fail with the upper bits cleared? If not, the bug is
        # reading undefined upper register bits.
        clean, g, img = one(i)
        rr, cc = _run(reference, [clean], g, img), _run(candidate, [clean], g, img)
        if (
            rr.status == cc.status == "ok"
            and ret(rr.outputs[0]) == ret(cc.outputs[0])
            and (not cases or rr.memory == cc.memory)
        ):
            ce.needs_upper_bits = True
        reason = "output mismatch" if diff is None else "memory mismatch"
        return TestResult(passed=False, reason=reason, counterexample=ce, inputs_tested=i)
    return TestResult(passed=True, inputs_tested=len(shown))


def bench_cpu() -> int | None:
    """CPU to pin benchmarks to (`OQED_BENCH_CPU`), or None to not pin."""
    v = os.environ.get("OQED_BENCH_CPU")
    return int(v) if v else None


BENCH_INPUTS = 1024


def bench_inputs(target: Target, seed: int = 1, n: int = BENCH_INPUTS) -> list[list[int]]:
    """Fixed inputs for timing, the same for every candidate: half uniform over
    each argument's type, half small magnitudes (|v| < 1024), shuffled so
    branchy code sees unpredictable branches. Replayed often enough, a short
    sequence is learned by the branch predictor; see inline.BENCH_INPUTS."""
    rng = random.Random(seed)
    out = []
    for i in range(n):
        args = []
        for t in target.args:
            if i % 2:
                v = _wrap(rng.getrandbits(bit_width(t)), t)
            else:
                v = rng.randrange(-1023, 1024) if is_signed(t) else rng.randrange(1024)
            args.append(to_register(v, t, 0))
        out.append(args)
    rng.shuffle(out)
    return out


BENCH_MEMORY_INPUTS = 64


def speedup(reference: bytes, candidate: bytes, target: Target, rounds: int = 7, reps: int = 31) -> float:
    """Reference ticks over candidate ticks, timed in alternation: the median of
    `rounds` paired ratios, so both sides see the same machine state (load from
    other processes, frequency changes). Identical code is exactly 1.0."""
    if reference == candidate:
        return 1.0
    ratios = []
    for _ in range(rounds):
        base = measure(reference, target, reps=reps).median
        cand = measure(candidate, target, reps=reps).median
        ratios.append(base / cand)
    return statistics.median(ratios)


# Copies of a body per timed call in `chain_kernel`: enough that the call's own overhead (5-7 ticks, more than
# a short function's whole latency) is a small share of each copy's time.
CHAIN_COPIES = 16
_LABEL_DEF = re.compile(r"^\s*([A-Za-z_.$][\w.$]*)\s*:")
_RET = re.compile(r"^(?:rep[ez]?\s+)?ret[qnw]?(?:\s+\w+)?$", re.IGNORECASE)
# The kernel's frame: a slot per argument register, sized so each copy starts with rsp 8 mod 16,
# as it would after a call.
_FRAME = 8 * len(ARG_REGS)


def _copy(body: str, labels: re.Pattern | None, k: int, end: str) -> list[str]:
    """`body` with its labels suffixed by `k` and each `ret` a jump to `end`."""
    out = []
    for line in body.splitlines():
        if labels:
            line = labels.sub(lambda m: f"{m.group(1)}_oqed{k}", line)
        label = _LABEL_DEF.match(line)
        head, rest = (line[: label.end()], line[label.end() :]) if label else ("", line)
        code = rest.split("#", 1)[0]
        stmts = [f"jmp {end}" if _RET.match(s.strip()) else s for s in code.split(";")]
        out.append(head + ";".join(stmts))
    return out


def chain_kernel(body: str, nargs: int, copies: int = CHAIN_COPIES) -> str:
    """A body running `copies` copies of `body` back to back, each `ret` a jump to the next copy, and
    each copy's arguments the caller's plus the previous copy's result ANDed to zero. That chains each
    copy on the one before through all its arguments, so a copy takes the body's latency from inputs to
    result, as it would inside a caller, with no call and return around it. Register arguments only."""
    if nargs > len(ARG_REGS):
        raise ValueError(f"{nargs} arguments: the stack-passed ones would move under the kernel's frame")
    names = {m.group(1) for line in body.splitlines() if (m := _LABEL_DEF.match(line))}
    alternatives = "|".join(map(re.escape, sorted(names, key=len, reverse=True)))
    labels = re.compile(rf"(?<![\w.$])({alternatives})(?![\w.$])") if names else None
    regs = ARG_REGS[:nargs]
    out = [f"sub rsp, {_FRAME}", *(f"mov [rsp + {8 * i}], {r}" for i, r in enumerate(regs)), "xor eax, eax"]
    for k in range(copies):
        end = f".Loqed_chain_{k}"
        out.append("and rax, 0")
        out += [f"mov {r}, [rsp + {8 * i}]\nadd {r}, rax" for i, r in enumerate(regs)]
        out += _copy(body, labels, k, end)
        out.append(f"{end}:")
    out += [f"add rsp, {_FRAME}", "ret"]
    return "\n".join(out) + "\n"


def chained_speedup(
    reference_asm: str, candidate_asm: str, target: Target, rounds: int = 7, reps: int = 31
) -> float:
    """`speedup` over the two bodies' `chain_kernel`s: their latencies, timed on this CPU, for functions
    too short for per-call timing to tell apart (both sit on the call's own overhead). Identical bodies
    are exactly 1.0."""
    if reference_asm == candidate_asm:
        return 1.0
    n = len(target.args)
    return speedup(
        assemble(chain_kernel(reference_asm, n)),
        assemble(chain_kernel(candidate_asm, n)),
        target,
        rounds,
        reps,
    )


def measure(code: bytes, target: Target, latency: bool = True, reps: int = 101, iters: int = 4096) -> Cycles:
    """TSC ticks per call (call overhead included), median and interquartile
    range over `reps` samples, each averaging `iters` calls over `bench_inputs`.
    With buffer arguments: over fixed memory inputs, all in one arena image
    (every buffer ends at its guard page, so each input's pointers are valid
    in the first input's image)."""
    if target.has_memory:
        lay, cases = memory_inputs(target, n=BENCH_MEMORY_INPUTS, seed=1)
        inputs, arena = [c.clean for c in cases], {"guard": lay.guard, "images": cases[0].image}
    else:
        inputs, arena = bench_inputs(target), {}
    r = oqed_harness.bench(code, inputs, iters=iters, reps=reps, latency=latency, cpu=bench_cpu(), **arena)
    if r.status != "ok":
        raise RuntimeError(f"benchmark failed: {r.status}")
    q1, med, q3 = statistics.quantiles(r.samples, n=4)
    return Cycles(median=round(med, 3), spread=round(q3 - q1, 3))
