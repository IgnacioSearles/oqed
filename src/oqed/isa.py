"""ISA fairness check: a candidate may only use instructions the baseline
compilers were allowed to use (`-march`). Neither `as` nor `llvm-mc` enforces
this, so we decode the machine code and check each instruction's CPUID
features."""

from __future__ import annotations

from iced_x86 import CpuidFeature, Decoder, FlowControl, Formatter, FormatterSyntax, Instruction, Mnemonic

_FEATURE_NAMES = {v: k for k, v in vars(CpuidFeature).items() if not k.startswith("_")}

# x86-64 psABI microarchitecture levels, as iced CpuidFeature names.
_BASE = {
    "INTEL8086",
    "INTEL186",
    "INTEL286",
    "INTEL386",
    "INTEL486",
    "X64",
    "CMOV",
    "CX8",
    "FPU",
    "MMX",
    "SSE",
    "SSE2",
    "FXSR",
    "MULTIBYTENOP",
}
_V2 = _BASE | {"SSE3", "SSSE3", "SSE4_1", "SSE4_2", "POPCNT", "CMPXCHG16B"}
_V3 = _V2 | {"AVX", "AVX2", "BMI1", "BMI2", "F16C", "FMA", "LZCNT", "MOVBE"}

MARCH_FEATURES: dict[str, set[str]] = {"x86-64": _BASE, "x86-64-v2": _V2, "x86-64-v3": _V3}

_STOPS = (
    FlowControl.UNCONDITIONAL_BRANCH,
    FlowControl.INDIRECT_BRANCH,
    FlowControl.RETURN,
    FlowControl.EXCEPTION,
)
_JUMPS = (FlowControl.UNCONDITIONAL_BRANCH, FlowControl.CONDITIONAL_BRANCH, FlowControl.CALL)


def reachable(code: bytes) -> list[Instruction]:
    """The instructions control can reach from the entry, in address order.
    Constant data after the last instruction is never decoded as code; data
    that a jump does reach is. A jump into the middle of an instruction is
    decoded from there too, so instructions can overlap (`verify` refuses
    that). Indirect jump targets are not followed."""
    dec = Decoder(64, code, ip=0)
    seen: dict[int, Instruction] = {}
    todo = [0]
    while todo:
        ip = todo.pop()
        if ip in seen or not 0 <= ip < len(code):
            continue
        dec.position = ip
        dec.ip = ip
        insn = dec.decode()
        seen[ip] = insn
        if insn.flow_control not in _STOPS:
            todo.append(insn.next_ip)
        if insn.flow_control in _JUMPS:
            todo.append(insn.near_branch_target)
    return [seen[ip] for ip in sorted(seen)]


def isa_violations(code: bytes, march: str) -> list[str]:
    """Instructions in `code` that need CPU features outside `march`, formatted
    as "insn (FEATURE)"; empty if the code is within the allowed ISA."""
    allowed = MARCH_FEATURES[march]
    fmt = Formatter(FormatterSyntax.INTEL)
    bad = []
    for insn in reachable(code):
        missing = [_FEATURE_NAMES[f] for f in insn.cpuid_features() if _FEATURE_NAMES[f] not in allowed]
        if missing:
            bad.append(f"{fmt.format(insn)} ({', '.join(missing)})")
    return bad


# Instructions a pure function never needs: system calls and traps (sandbox
# escape attempts or crashes) and sources of nondeterminism.
_FORBIDDEN = {
    getattr(Mnemonic, m)
    for m in "SYSCALL SYSENTER INT INT1 INT3 INTO HLT IN OUT CLI STI "
    "RDTSC RDTSCP RDRAND RDSEED RDPID RDPMC CPUID XGETBV".split()
}


def forbidden_instructions(code: bytes) -> list[str]:
    fmt = Formatter(FormatterSyntax.INTEL)
    return [fmt.format(i) for i in reachable(code) if i.mnemonic in _FORBIDDEN]
