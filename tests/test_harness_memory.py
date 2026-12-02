"""Buffer arguments: memory is compared byte for byte after each call, and
reading or writing past a buffer's end crashes on its guard page."""

from pathlib import Path

import oqed_harness
import pytest

from oqed import harness
from oqed.targets import Target, load_target
from oqed.toolchain import assemble, compile_to_asm

SOURCES = {
    "sum_u8": (
        "uint32_t sum_u8(const uint8_t *p, size_t n) {\n"
        "    uint32_t s = 0;\n"
        "    for (size_t i = 0; i < n; i++) s += p[i];\n"
        "    return s;\n"
        "}\n",
        ["u8[b]", "u64"],
        "u32",
    ),
    "add1_u32": (
        "void add1_u32(uint32_t *p, size_t n) {\n    for (size_t i = 0; i < n; i++) p[i] += 1;\n}\n",
        ["u32[b]", "u64"],
        "void",
    ),
    "quad_sum": (
        "struct quad { int32_t x, y, z, w; };\n"
        "int32_t quad_sum(const struct quad *q) { return q->x + q->y + q->z + q->w; }\n",
        ["u8[16]"],
        "i32",
    ),
}


def write_target(d: Path, name: str) -> Target:
    """One of SOURCES as a target directory in `d`."""
    src, args, ret = SOURCES[name]
    (d / "func.c").write_text(f"#include <stddef.h>\n#include <stdint.h>\n\n{src}")
    (d / "meta.toml").write_text(
        f'function = "{name}"\ncategory = "memory"\nargs = {args!r}\nret = "{ret}"\n'
        'loop_free = false\nsource = "test"\nlicense = "original"\n'.replace("'", '"')
    )
    return load_target(d)


@pytest.fixture(scope="module")
def targets(tmp_path_factory):
    out = {}
    for name in SOURCES:
        t = write_target(tmp_path_factory.mktemp(name), name)
        out[name] = (t, assemble(compile_to_asm(t, "clang", constants=True)))
    return out


def code(*insns: str) -> bytes:
    return assemble("".join(f"\t{i}\n" for i in insns))


SUM_LOOP = ("xor eax, eax", "test rsi, rsi", "jz .Ldone", "xor ecx, ecx", ".Lloop:")
SUM_BODY = ("movzx edx, byte ptr [rdi + rcx]", "add eax, edx", "inc rcx", "cmp rcx, rsi")


@pytest.mark.parametrize("name", sorted(SOURCES))
def test_clang_and_gcc_agree(targets, name):
    t, clang = targets[name]
    res = harness.difftest(t, clang, assemble(compile_to_asm(t, "gcc", constants=True)))
    assert res.passed, res


def test_scalar_rewrite_of_a_vectorized_loop_passes(targets):
    t, ref = targets["sum_u8"]
    res = harness.difftest(t, ref, code(*SUM_LOOP, *SUM_BODY, "jne .Lloop", ".Ldone:", "ret"))
    assert res.passed, res


def test_reading_one_past_the_end_crashes(targets):
    t, ref = targets["sum_u8"]
    # `jbe` runs the loop once more, reading p[n]: the first byte of the guard page.
    res = harness.difftest(t, ref, code(*SUM_LOOP, *SUM_BODY, "jbe .Lloop", ".Ldone:", "ret"))
    assert not res.passed and res.reason == "crashed (SIGSEGV)"


def test_skipping_an_element_is_an_output_mismatch(targets):
    t, ref = targets["sum_u8"]
    # Starts at p[1].
    head = ("xor eax, eax", "mov ecx, 1", ".Lloop:", "cmp rcx, rsi", "jae .Ldone")
    res = harness.difftest(t, ref, code(*head, *SUM_BODY[:3], "jmp .Lloop", ".Ldone:", "ret"))
    assert not res.passed and res.reason == "output mismatch"
    assert isinstance(res.counterexample.args["a"], str) and res.counterexample.args["a"].startswith("u8[")


ADD_LOOP = ("test rsi, rsi", "jz .Ldone", "xor ecx, ecx", ".Lloop:")
ADD_TAIL = ("inc rcx", "cmp rcx, rsi", "jne .Lloop", ".Ldone:", "ret")


def test_void_function_is_judged_by_memory(targets):
    t, ref = targets["add1_u32"]
    good = code(*ADD_LOOP, "add dword ptr [rdi + 4*rcx], 1", *ADD_TAIL)
    assert harness.difftest(t, ref, good).passed
    res = harness.difftest(t, ref, code(*ADD_LOOP, "add dword ptr [rdi + 4*rcx], 2", *ADD_TAIL))
    ce = res.counterexample
    assert res.reason == "memory mismatch" and ce.where == "a[0]" and ce.got == ce.expected + 1


def test_write_before_the_buffer_is_caught(targets):
    t, ref = targets["add1_u32"]
    clobber = code("mov dword ptr [rdi - 4], 0", *ADD_LOOP, "add dword ptr [rdi + 4*rcx], 1", *ADD_TAIL)
    res = harness.difftest(t, ref, clobber)
    assert res.reason == "memory mismatch" and res.counterexample.where == "memory outside the buffers"


def test_struct_fields_read_at_the_right_offsets(targets):
    t, ref = targets["quad_sum"]
    good = code("mov eax, [rdi]", "add eax, [rdi + 4]", "add eax, [rdi + 8]", "add eax, [rdi + 12]", "ret")
    assert harness.difftest(t, ref, good).passed
    swapped = code("mov eax, [rdi]", "add eax, [rdi + 4]", "add eax, [rdi + 8]", "add eax, [rdi + 8]", "ret")
    assert not harness.difftest(t, ref, swapped).passed


def test_buffers_end_at_their_guard_page_and_lengths_cover_edges(targets):
    t, _ = targets["add1_u32"]
    lay, cases = harness.memory_inputs(t)
    assert lay.guard == [False, True]
    for c in cases:
        assert c.regs[0] + 4 * c.regs[1] == oqed_harness.ARENA_BASE + harness.PAGE
    lengths = {c.regs[1] for c in cases}
    assert set(harness.LENGTH_EDGES) <= lengths and max(lengths) == harness.MAX_ELEMS


def test_measure_with_memory(targets):
    t, ref = targets["sum_u8"]
    c = harness.measure(ref, t, reps=11, iters=256)
    assert c.median > 0
