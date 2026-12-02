"""The verifier must never call a wrong rewrite equivalent.

Each wrong rewrite below is a realistic mistake. Most also fail differential
testing; `test_single_input_bug_needs_the_proof` is one that testing misses.
"""

import logging

import pytest

from oqed import harness
from oqed.targets import load_all, load_target
from oqed.toolchain import assemble, compile_to_asm
from oqed.verify import check_sync

logging.getLogger("angr").setLevel(logging.ERROR)


def code(*insns: str) -> bytes:
    return assemble("".join(f"\t{i}\n" if not i.endswith(":") else f"{i}\n" for i in insns))


def clang(name: str) -> bytes:
    return assemble(compile_to_asm(load_target(name), "clang"))


ROUND_UP_GOOD = (
    "lea eax, [rdi - 1]",
    "lzcnt eax, eax",
    "movabs rcx, 0x100000000",
    "shrx rax, rcx, rax",
    "ret",
)

WRONG = {
    "shift_count_wraps": (
        "round_up_pow2_u32",
        ("lea eax, [rdi - 1]", "lzcnt eax, eax", "mov ecx, 1", "neg eax", "shlx eax, ecx, eax", "ret"),
    ),
    "reads_undefined_upper_bits": (
        "round_up_pow2_u32",
        (
            "lea rax, [rdi - 1]",
            "lzcnt rax, rax",
            "mov ecx, 1",
            "neg eax",
            "add eax, 64",
            "shlx rax, rcx, rax",
            "ret",
        ),
    ),
    "off_by_one_missing_decrement": (
        "round_up_pow2_u32",
        ("mov eax, edi", "lzcnt eax, eax", "movabs rcx, 0x100000000", "shrx rax, rcx, rax", "ret"),
    ),
    "wrong_flag_setge_for_setg": (
        "sign32",
        ("xor eax, eax", "test edi, edi", "setge al", "shr edi, 31", "sub eax, edi", "ret"),
    ),
    "wrong_sign_extension": (
        "avg_floor_u32",
        ("movsxd rax, edi", "movsxd rcx, esi", "add rax, rcx", "shr rax, 1", "ret"),
    ),
    "overflow_in_32_bits": ("avg_floor_u32", ("lea eax, [rdi + rsi]", "shr eax, 1", "ret")),
    "clobbers_callee_saved_rbx": (
        "round_up_pow2_u32",
        ("lea ebx, [rdi - 1]", "lzcnt eax, ebx", "movabs rcx, 0x100000000", "shrx rax, rcx, rax", "ret"),
    ),
    "unbalanced_stack": (
        "isolate_lowest_u32",
        ("push rbx", "mov eax, edi", "neg eax", "and eax, edi", "ret"),
    ),
    "reads_garbage_register": (
        "isolate_lowest_u32",
        ("mov eax, edi", "neg eax", "and eax, edi", "xor eax, r8d", "ret"),
    ),
    "single_input_bug": (
        "abs32",
        (
            "mov eax, edi",
            "neg eax",
            "cmovs eax, edi",
            "cmp edi, 0x2a2a2a2a",
            "jne 1f",
            "inc eax",
            "1:",
            "ret",
        ),
    ),
    "bsr_undefined_on_zero": ("floor_log2_smear_u32", ("bsr eax, edi", "ret")),
    "absolute_memory_access": ("isolate_lowest_u32", ("mov eax, dword ptr [0x1000]", "ret")),
}


@pytest.mark.parametrize("case", WRONG, ids=str)
def test_wrong_rewrite_is_never_proven(case):
    name, insns = WRONG[case]
    r = check_sync(load_target(name), clang(name), code(*insns))
    assert r.status != "equivalent", r
    if r.status == "not_equivalent":
        assert r.counterexample is not None


def test_not_equivalent_counterexamples_are_concrete():
    t = load_target("round_up_pow2_u32")
    r = check_sync(t, clang(t.name), code(*WRONG["reads_undefined_upper_bits"][1]))
    assert r.status == "not_equivalent"
    assert "upper bits" in r.reason


def test_single_input_bug_needs_the_proof():
    t = load_target("abs32")
    cand = code(*WRONG["single_input_bug"][1])
    assert harness.difftest(t, clang(t.name), cand).passed  # testing misses it
    r = check_sync(t, clang(t.name), cand)
    assert r.status == "not_equivalent"
    assert r.counterexample == {"a": 0x2A2A2A2A}


def test_unsupported_cases_are_unknown_not_rejected_as_wrong():
    for case in ("bsr_undefined_on_zero", "absolute_memory_access"):
        name, insns = WRONG[case]
        assert check_sync(load_target(name), clang(name), code(*insns)).status == "unknown", case


GOOD = {
    "lzcnt_round_up": ("round_up_pow2_u32", ROUND_UP_GOOD),
    "garbage_read_cancels_out": (
        "isolate_lowest_u32",
        ("mov eax, edi", "neg eax", "and eax, edi", "add eax, r8d", "sub eax, r8d", "ret"),
    ),
    "junk_above_narrow_return": (
        "clamp_u8",
        (
            "mov eax, edi",
            "sar eax, 31",
            "not eax",
            "test edi, 0xffffff00",
            "cmove eax, edi",
            "or eax, 0x1200",
            "ret",
        ),
    ),
    "saves_and_restores_rbx": (
        "isolate_lowest_u32",
        ("push rbx", "mov ebx, edi", "neg ebx", "and ebx, edi", "mov eax, ebx", "pop rbx", "ret"),
    ),
    "parity_popcnt": ("parity_u32", ("popcnt eax, edi", "and eax, 1", "ret")),
    # A loop bounded by the bit width: every path returns within 32 iterations.
    "popcount_loop": (
        "popcount_swar_u32",
        ("xor eax, eax", "1:", "test edi, edi", "jz 2f", "blsr edi, edi", "inc eax", "jmp 1b", "2:", "ret"),
    ),
    "tzcnt_for_a_loop": ("ctz_loop_u32", ("tzcnt eax, edi", "ret")),
    # A backward jump that is not a loop: the shared tail sits before the branch.
    "backward_jump_to_shared_tail": (
        "abs32",
        ("mov eax, edi", "jmp 2f", "1:", "ret", "2:", "neg eax", "cmovs eax, edi", "jmp 1b"),
    ),
}


@pytest.mark.parametrize("case", GOOD, ids=str)
def test_correct_rewrite_is_proven(case):
    name, insns = GOOD[case]
    r = check_sync(load_target(name), clang(name), code(*insns))
    assert r.status == "equivalent", r


@pytest.mark.parametrize("target", [t for t in load_all() if t.loop_free], ids=lambda t: t.name)
def test_clang_and_gcc_are_proven_equivalent(target):
    gcc = assemble(compile_to_asm(target, "gcc"))
    r = check_sync(target, clang(target.name), gcc)
    assert r.status == "equivalent", r


# Loops whose every path ends within the bound: gcc's loop against clang's
# (bitreverse: clang unrolls all 32 iterations, gcc keeps the loop).
BOUNDED_LOOPS = ["ctz_loop_u32", "parity_loop_u32", "mul_shift_add_u32", "bitreverse_loop_u32"]


@pytest.mark.parametrize("name", BOUNDED_LOOPS)
def test_loops_with_a_bounded_trip_count_are_fully_proven(name):
    t = load_target(name)
    r = check_sync(t, clang(name), assemble(compile_to_asm(t, "gcc")))
    assert r.status == "equivalent", r


def test_a_wrong_fixed_loop_count_is_caught():
    t = load_target("bitreverse_loop_u32")
    loop31 = code("mov edx, 31", "xor eax, eax", "1:", "mov ecx, edi", "add eax, eax", "shr edi, 1",
                  "and ecx, 1", "or eax, ecx", "dec edx", "jnz 1b", "ret")  # fmt: skip
    r = check_sync(t, clang(t.name), loop31)
    assert r.status == "not_equivalent", r


# x mod 3 by subtraction: up to 1.4 billion iterations, so only a bounded proof.
MOD3 = ("mov eax, edi", "1:", "cmp eax, 3", "jb 2f", "sub eax, 3", "jmp 1b", "2:", "ret")


def test_long_loops_get_a_bounded_proof():
    t = load_target("ctz_loop_u32")  # any u32 -> u32 signature
    rotated = code("mov eax, edi", "jmp 2f", "1:", "add eax, -3", "2:", "cmp eax, 2", "ja 1b", "ret")
    r = check_sync(t, code(*MOD3), rotated)
    assert r.status == "bounded" and r.bound == 64, r


def test_a_bug_within_the_bound_is_caught():
    t = load_target("ctz_loop_u32")
    stops_at_3 = code("mov eax, edi", "1:", "cmp eax, 3", "jbe 2f", "sub eax, 3", "jmp 1b", "2:", "ret")
    r = check_sync(t, code(*MOD3), stops_at_3)
    assert r.status == "not_equivalent" and r.counterexample["a"] % 3 == 0, r


def test_a_bug_beyond_the_bound_is_not_seen():
    """What a bounded proof leaves out: an input the reference takes more than
    64 iterations on."""
    t = load_target("ctz_loop_u32")
    special = code("cmp edi, 1000", "je 3f", *MOD3, "3:", "mov eax, 7", "ret")
    r = check_sync(t, code(*MOD3), special)
    assert r.status == "bounded" and r.bound == 64, r


def test_restart_does_not_break_other_checks():
    """A timeout elsewhere kills the whole pool; checks running in it retry."""
    import threading
    import time

    from oqed.verify import Verifier

    t = load_target("mulhi_u32_portable")
    slow = code("mov eax, edi", "mul esi", "mov eax, edx", "ret")  # nonlinear: runs to the solver limit
    v = Verifier(workers=2, timeout_s=4)
    try:
        out = {}
        th = threading.Thread(target=lambda: out.setdefault("r", v.check(t, clang(t.name), slow)))
        th.start()
        time.sleep(1.5)
        v._restart(v._pool)  # what a timed-out check does
        th.join()
        assert out["r"].status in ("unknown", "equivalent")
        rt = load_target("round_up_pow2_u32")
        assert v.check(rt, clang(rt.name), code(*ROUND_UP_GOOD)).status == "equivalent"
    finally:
        v.close()


def test_reading_its_own_constant_is_proven():
    body = "\tpopcnt eax, edi\n\tand eax, dword ptr [rip + .Lone]\n\tret\n\t.p2align 2\n.Lone:\n\t.long 1\n"
    assert check_sync(load_target("parity_u32"), clang("parity_u32"), assemble(body)).status == "equivalent"


def test_writing_its_own_constant_is_unsupported():
    body = "\tmov dword ptr [rip + .Lone], 1\n\tpopcnt eax, edi\n\tand eax, 1\n\tret\n.Lone:\n\t.long 1\n"
    r = check_sync(load_target("parity_u32"), clang("parity_u32"), assemble(body))
    assert r.status == "unknown" and "own constants" in r.reason
