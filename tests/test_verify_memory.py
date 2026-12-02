"""The prover on functions that take buffers: contents are shared symbolic
values, every byte within a buffer's length must match afterwards, and an
access outside the buffers is never proven."""

import logging

import pytest
from test_harness_memory import write_target

from oqed.toolchain import assemble, compile_to_asm
from oqed.verify import check_sync

logging.getLogger("angr").setLevel(logging.ERROR)

TIMEOUT_MS = 60_000


def code(*insns: str) -> bytes:
    return assemble("".join(f"{i}\n" if i.endswith(":") else f"\t{i}\n" for i in insns))


@pytest.fixture(scope="module")
def target(tmp_path_factory):
    def get(name: str):
        return write_target(tmp_path_factory.mktemp(name), name)

    return get


QUAD = ("mov eax, [rdi]", "add eax, [rdi + 4]", "add eax, [rdi + 8]", "add eax, [rdi + 12]", "ret")


def test_struct_rewrite_is_proven(target):
    t = target("quad_sum")
    ref = assemble(compile_to_asm(t, "clang", constants=True))
    assert check_sync(t, ref, code(*QUAD), TIMEOUT_MS).status == "equivalent"
    gcc = assemble(compile_to_asm(t, "gcc", constants=True))
    assert check_sync(t, ref, gcc, TIMEOUT_MS).status == "equivalent"


def test_wrong_field_is_a_counterexample(target):
    t = target("quad_sum")
    ref = assemble(compile_to_asm(t, "clang", constants=True))
    r = check_sync(t, ref, code(*QUAD[:3], "add eax, [rdi + 8]", "ret"), TIMEOUT_MS)
    assert r.status == "not_equivalent" and r.reason.startswith("returns")
    assert r.counterexample["a"].startswith("u8[16]: ")


def test_reading_past_the_struct_is_not_proven(target):
    t = target("quad_sum")
    ref = assemble(compile_to_asm(t, "clang", constants=True))
    # Adds a fifth field, which happens to be zero in no way the C promises.
    r = check_sync(t, ref, code(*QUAD[:4], "add eax, [rdi + 16]", "ret"), TIMEOUT_MS)
    assert r.status == "not_equivalent" and "crashes" in r.reason


ADD_HEAD = ("test rsi, rsi", "jz .Ldone", "xor ecx, ecx", ".Lloop:")
ADD_TAIL = ("inc rcx", "cmp rcx, rsi", "jne .Lloop", ".Ldone:", "ret")
ADD1_SCALAR = (*ADD_HEAD, "add dword ptr [rdi + 4*rcx], 1", *ADD_TAIL)
# The same loop, counting down from the end.
ADD1_DOWN = ("test rsi, rsi", "jz .Ldone", ".Lloop:", "add dword ptr [rdi + 4*rsi - 4], 1", "dec rsi",
             "jnz .Lloop", ".Ldone:", "ret")  # fmt: skip


def test_loop_rewrite_is_proven_up_to_a_bound(target):
    t = target("add1_u32")
    r = check_sync(t, code(*ADD1_SCALAR), code(*ADD1_DOWN), TIMEOUT_MS)
    assert r.status == "bounded" and r.bound >= 1, r


def test_wrong_write_is_a_counterexample(target):
    t = target("add1_u32")
    wrong = (*ADD_HEAD, "add dword ptr [rdi + 4*rcx], 2", *ADD_TAIL)
    r = check_sync(t, code(*ADD1_SCALAR), code(*wrong), TIMEOUT_MS)
    assert r.status == "not_equivalent" and r.reason.startswith("a[0] is"), r


def test_write_outside_the_buffer_is_a_counterexample(target):
    t = target("add1_u32")
    r = check_sync(t, code(*ADD1_SCALAR), code("mov dword ptr [rdi - 4], 7", *ADD1_SCALAR), TIMEOUT_MS)
    assert r.status == "not_equivalent" and "outside the buffers" in r.reason, r


def test_vectorized_clang_is_never_rejected(target):
    t = target("add1_u32")
    clang = assemble(compile_to_asm(t, "clang", constants=True))
    r = check_sync(t, code(*ADD1_SCALAR), clang, TIMEOUT_MS)
    assert r.status != "not_equivalent", r
