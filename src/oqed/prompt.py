"""Prompts and reply parsing.

Every model gets the same plain-text contract (Muse Spark Open on Baseten has
no structured output). The stable part of the prompt (rules, C source,
baselines) comes first so providers can reuse cached input across calls; the
search state (best candidates, recent failures) comes last.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .targets import ARG_REGS, ArgType, Target, bit_width, buffer, c_signature
from .toolchain import DATA_DIRECTIVE, data_start

SYSTEM = """You are an expert x86-64 performance engineer acting as a superoptimizer.
You rewrite small, hot functions into faster assembly that is exactly equivalent
to the C source for every possible input.

Rules for the code you write:
- Intel syntax without `%` prefixes (GNU as `.intel_syntax noprefix`), function body only:
  instructions and local labels like `1:` or `.Lskip:`. No function label, and no directives
  except for constant data.
- Constant data (vector masks, lookup tables) goes after the final `ret`: an alignment, a
  label and data directives (`.p2align 5`, `.Lmask:`, `.long 1, 2, 3, 4, 5, 6, 7, 8`), read
  rip-relative (`vmovdqu ymm0, [rip + .Lmask]`). Never write to it.
- System V AMD64 ABI. Integer arguments arrive in rdi, rsi, rdx, rcx; the result goes in rax.
- For arguments narrower than 64 bits, only the low 32 bits of the register are defined
  (8/16-bit types are already sign/zero-extended to 32 bits). The upper 32 bits are garbage.
- For results narrower than 64 bits, only the low bits of rax matching the return type matter.
- Preserve rbx, rbp, r12-r15 and rsp. rax, rcx, rdx, rsi, rdi, r8-r11 are free scratch.
- No memory accesses except your own constant data (and, when the function takes pointers, the
  buffers they point to: see the notes below). No calls, no system instructions. End with `ret`.
- Every instruction must contribute to the result. Padding a known answer with unused
  instructions to make it look new wastes an attempt.
- Allowed ISA: x86-64-v3 (up to AVX2, BMI1, BMI2, LZCNT, POPCNT, MOVBE, FMA, F16C).
  Not allowed: AVX-512, PCLMULQDQ, AES, SHA, ADX, or anything newer (vpbroadcastd from a
  general register is AVX-512: `vmovd xmm0, eax` then `vpbroadcastd xmm0, xmm0`).

The assembler rejects these; check every line before replying:
- Both operands the same width (`add r10, edx` is invalid), except movzx/movsx/movsxd. A
  32-bit write zeroes the upper half, so widen with `mov r32, r32` or `movsxd r64, r32`.
- Variable shift counts only in cl (`shl rax, cl`); shlx/shrx/sarx/bzhi take same-width registers.
- Immediates are at most 32 bits, sign-extended (mov to memory, cmp, test, add, and):
  load a wider constant into a register first.
- An address is base + index*{1,2,4,8} + displacement: at most two registers. A
  RIP-relative symbol takes no index: `lea r11, [rip+table]`, then `[r11+rax*4]`.
- Real mnemonics only: sete/setb/cmovne..., no AT&T suffixes (bsfl, movl). Unique labels.

Optimize for latency of one call (the critical path from arguments to rax), then
for fewer instructions/uops. Correctness is checked by testing and an SMT proof,
so subtle mistakes (edge cases like 0, INT_MIN, all-ones; flags; shift counts that
wrap; reading the garbage upper half of a 32-bit argument) get caught and wasted.

Reply in exactly this format:
<explanation>One sentence naming the trick.</explanation>
<asm>
...instructions...
</asm>"""


def _arg_reg(i: int, t: ArgType) -> str:
    if buffer(t) or bit_width(t) == 64:
        return ARG_REGS[i]
    return "e" + ARG_REGS[i][1:]  # rdi -> edi


def _arg_note(i: int, t: ArgType) -> str:
    name = chr(ord("a") + i)
    if (b := buffer(t)) is None:
        return f"{name}: {t} in {_arg_reg(i, t)}"
    n = f"{b.count}" if b.count is not None else chr(ord("a") + b.count_arg)
    return f"{name}: pointer to {n} elements of {b.elem} ({n} * {b.elem_bytes} bytes) in {ARG_REGS[i]}"


def _type_notes(target: Target) -> str:
    args = ", ".join(_arg_note(i, t) for i, t in enumerate(target.args))
    if target.ret == "void":
        return f"Arguments: {args}. Returns nothing: only memory counts."
    return f"Arguments: {args}. Return: {target.ret} in {'rax' if bit_width(target.ret) == 64 else 'eax'}."


MEMORY_NOTE = (
    "This function works on memory through its pointer arguments. What must match the C is the "
    "return value (if any) and every byte of every buffer afterwards. The contract: each pointer "
    "is valid for exactly the elements stated above and is never NULL; a buffer may end right "
    "before an unmapped page, so never read or write past its end (not even to round up to a "
    "vector width: handle the tail) and never touch memory before its start; buffers never "
    "overlap; a pointer is aligned only to its element size. Lengths are anywhere from 0 to a few "
    "hundred elements. Speed is measured by calling the function over a spread of lengths, so "
    "optimize the time per call, loops included, not one path's latency."
)


@dataclass
class BaselineInfo:
    compiler: str
    asm: str
    mca_latency: float
    mca_rthroughput: float
    measured_latency: float | None


@dataclass
class CandidateInfo:
    asm: str
    explanation: str
    measured_latency: float | None = None
    failure: str | None = None  # stage: reason (+ counterexample)
    status: str | None = None  # proven / tested_only, for candidates that beat -O3


@dataclass
class SearchState:
    """What the model sees about the search so far."""

    best: list[CandidateInfo]  # beat -O3, fastest first
    near: list[CandidateInfo]  # correct but not faster than -O3, fastest first
    failures: list[CandidateInfo]  # recent mistakes, with their code
    tried: list[str]  # one line per distinct idea tried so far
    parent: int | None = None  # index into `best` (or `near` when there is no best) to mutate
    hint: str | None = None
    best_report: str | None = None  # llvm-mca bottleneck analysis of the current best


# llvm-mca's per-instruction tables grow with the function: 300k characters for protobuf-c's
# 1,000-instruction get_packed_size, past a 131k-token context such as gpt-oss's. Past this size the
# prompt keeps the summary and the per-iteration resource pressure.
MCA_REPORT_CHARS = 20_000


def mca_summary(report: str, limit: int = MCA_REPORT_CHARS) -> str:
    """The report as it is when it fits in `limit` characters; else its summary and per-iteration pressure."""
    if len(report) <= limit:
        return report
    cuts = [i for i in (report.find("Critical sequence"), report.find("Instruction Info:")) if i > 0]
    head = report[: min(cuts)] if cuts else report[:limit]
    start, end = (
        report.find("Resource pressure per iteration:"),
        report.find("Resource pressure by instruction:"),
    )
    pressure = report[start:end] if 0 <= start < end else ""
    return (
        f"{head.rstrip()}\n\n{pressure.strip()}\n\n(per-instruction tables left out: too long for the prompt)"
    )


def target_context(
    target: Target, baselines: list[BaselineInfo], mca_report: str, latency_note: str = ""
) -> str:
    # A project slice keeps a blank line for every preprocessor line and comment it dropped.
    source = re.sub(r"\n(?:[ \t]*\n){2,}", "\n\n", target.c_source.strip())
    parts = [
        f"Function to optimize:\n```{'cpp' if target.lang == 'c++' else 'c'}\n{source}\n```",
        f"Signature: `{c_signature(target)}`. {_type_notes(target)}",
    ]
    if target.lang == "c++":
        parts.append(CPP_NOTE.format(qualified=target.qualified or target.function, symbol=target.sym))
    for b in baselines:
        m = f", measured {b.measured_latency:.2f} TSC ticks" if b.measured_latency else ""
        tp = f", throughput {b.mca_rthroughput} cycles" if b.mca_rthroughput else ""
        parts.append(
            f"{b.compiler} -O3 -march=x86-64-v3 output (llvm-mca: latency {b.mca_latency}"
            f"{tp}{m}):\n```asm\n{b.asm.rstrip()}\n```"
        )
    if mca_report:
        parts.append(f"llvm-mca report for the clang output:\n```\n{mca_summary(mca_report).strip()}\n```")
    if target.has_memory:
        parts.append(MEMORY_NOTE)
    if latency_note:
        parts.append(latency_note)
    return "\n\n".join(parts)


CPP_NOTE = (
    "This is C++: `{qualified}`, symbol `{symbol}`. A method gets `this` as its first argument "
    "(rdi) and references arrive as pointers; `bool` is one byte, 0 or 1. Name other functions "
    "by their mangled symbols as the listings do (`call _ZN...`), never by their C++ names."
)

# One is picked per volume-tier call so parallel calls explore different directions
# instead of converging on the same answer.
HINTS = [
    "Consider BMI1/BMI2 instructions (andn, blsi, blsr, blsmsk, bzhi, shlx/shrx/sarx, rorx, pdep/pext).",
    "Consider flag tricks: setcc, cmovcc, sbb/adc to materialize masks, carry and overflow flags.",
    "Consider lea for fused add/shift/scale arithmetic.",
    "Consider widening to 64-bit arithmetic so overflow and edge cases disappear.",
    "Consider count instructions (lzcnt, tzcnt, popcnt) and what they return for zero.",
    "Consider Hacker's Delight identities that replace multi-step sequences.",
    "Minimize the number of instructions on the critical path; independent work is nearly free.",
    "Consider whether fewer, cheaper uops beat a shorter dependency chain here.",
    "Consider multiplication or division-by-constant tricks.",
    "Consider SSE/AVX2 scalar or SWAR approaches if they shorten the chain.",
]


def _listing(c: CandidateInfo, label: str | None = None) -> str:
    lat = f"{c.measured_latency:.2f} ticks" if c.measured_latency else "unmeasured"
    status = {
        "proven": ", proven equivalent",
        "bounded": ", proven up to a loop bound",
        "tested_only": ", tested",
    }.get(c.status or "", "")
    head = f"{label}: " if label else "- "
    return f"{head}{c.explanation} ({lat}{status})\n```asm\n{c.asm.rstrip()}\n```"


def search_state(st: SearchState, reasoning: bool) -> str:
    """The search-dependent tail of the prompt.

    Volume-tier calls each mutate one parent from the population. Reasoning-tier
    calls see everything, including the bottleneck report of the current best,
    and are asked for a different approach."""
    parts = []
    pool, pool_name = (st.best, "best") if st.best else (st.near, "near")
    parent = pool[st.parent] if st.parent is not None and st.parent < len(pool) else None
    if st.best:
        parts.append("Candidates that beat -O3 so far (fastest first):")
        parts += [_listing(c) for c in st.best]
    elif st.near:
        parts.append("Nothing has beaten -O3 yet. Correct candidates that came closest (fastest first):")
        parts += [_listing(c) for c in st.near]
    if st.failures:
        parts.append("Recent failed attempts (do not repeat these mistakes):")
        for c in st.failures:
            parts.append(f"- {c.explanation} -> {c.failure}\n```asm\n{c.asm.rstrip()}\n```")
    if st.tried:
        parts.append(
            "Ideas already tried, with their outcome. Do not resubmit any of them, even with different\n"
            "registers or instruction order:\n" + "\n".join(f"- {t}" for t in st.tried)
        )
    if reasoning:
        if st.best_report:
            report = st.best_report.strip()
            parts.append(f"llvm-mca bottleneck analysis of the current best:\n```\n{report}\n```")
        parts.append(
            "The search has stalled: recent attempts did not beat the best. Step back and analyse the\n"
            "critical path and the bottleneck report. Then propose a substantially different approach,\n"
            "not a small tweak of the candidates above."
        )
    elif parent is not None:
        what = "shorten its critical path or remove instructions" if pool_name == "best" else "make it faster"
        parts.append(
            f"Start from this candidate and {what}:\n{_listing(parent, 'Parent')}\n"
            "Your answer must differ from every candidate shown above."
        )
    else:
        parts.append("Write a faster equivalent of the compiler output.")
    if st.hint and not reasoning:
        parts.append(f"Direction for this attempt: {st.hint}")
    return "\n\n".join(parts)


def build_messages(context: str, state: str) -> list[dict]:
    return [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": f"{context}\n\n{state}"},
    ]


class ParseError(ValueError):
    pass


_DIRECTIVE = re.compile(r"^\.(?!L\w*:)")


def parse_reply(text: str, function: str) -> tuple[str, str]:
    """Return (explanation, asm body) from a model reply."""
    m = re.search(r"<asm>(.*?)(?:</asm>|$)", text, re.S)
    if not m:
        m = re.search(r"```(?:asm|nasm|x86asm|gas|s)?\n(.*?)```", text, re.S)
    if not m:
        raise ParseError("no <asm> block in reply")
    e = re.search(r"<explanation>(.*?)</explanation>", text, re.S)
    explanation = " ".join(e.group(1).split()) if e else ""

    lines = []
    for raw in m.group(1).replace("```", "").splitlines():
        line = re.split(r"\s(?:#|//|;)|^(?:#|//|;)", raw, maxsplit=1)[0].strip()
        if not line or (_DIRECTIVE.match(line) and not DATA_DIRECTIVE.match(line)):
            continue
        if line == f"{function}:":
            continue  # the model repeated the function label
        lines.append(line if line.endswith(":") else f"\t{line}")
    # Directives survive only as constant data after the last instruction.
    cut = data_start([ln.strip() for ln in lines])
    lines = [ln for i, ln in enumerate(lines) if i >= cut or not _DIRECTIVE.match(ln.strip())]
    if not lines:
        raise ParseError("empty <asm> block")
    return explanation, "\n".join(lines) + "\n"
