from pathlib import Path

import pytest
from pydantic import ValidationError

from oqed.targets import Buffer, Target, buffer, c_signature, load_all


def target(args: list[str], ret: str = "u32") -> Target:
    return Target(
        name="t",
        function="f",
        category="test",
        args=args,
        ret=ret,
        loop_free=False,
        source="test",
        license="original",
        c_source="",
        path=Path("."),
    )


def test_buffer_specs():
    assert buffer("u32") is None
    assert buffer("u8[24]") == Buffer(elem="u8", count=24)
    assert buffer("i16[b]") == Buffer(elem="i16", count_arg=1)
    assert buffer("u64[b]").elem_bytes == 8
    assert buffer("u8[0]") is None and buffer("f32[4]") is None


def test_buffer_length_must_come_from_an_integer_argument():
    assert target(["u8[b]", "u64"]).has_memory
    with pytest.raises(ValidationError, match="length"):
        target(["u8[c]", "u64"])  # no third argument
    with pytest.raises(ValidationError, match="length"):
        target(["u8[b]", "u8[4]"])  # the length is itself a buffer
    with pytest.raises(ValidationError, match="neither"):
        target(["f32"])


def test_c_signature_with_pointers_and_void():
    assert c_signature(target(["u32[b]", "u64", "i8"], "void")) == "void f(uint32_t *a, uint64_t b, int8_t c)"


def test_integer_benchmarks_have_no_memory():
    assert not any(t.has_memory for t in load_all())
