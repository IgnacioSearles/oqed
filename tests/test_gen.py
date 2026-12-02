"""Generated problems: deterministic per seed, free of undefined behavior by
construction (the clang/gcc check is the backstop), and deduplicated."""

import logging

from oqed import gen

logging.getLogger("angr").setLevel(logging.ERROR)


def test_same_seed_same_function():
    assert gen.generate(7) == gen.generate(7)
    assert gen.generate(7) != gen.generate(8)


def test_generated_problems_pass_the_bar():
    found, stats = gen.generate_problems(range(40), workers=4)
    assert len(found) >= 10, stats
    assert "clang and gcc disagree" not in stats and not any(k.startswith("error") for k in stats), stats
    assert {p.source for p in found} == {"generated"} and all(p.ref_asm for p in found)
    assert len({(tuple(p.args), p.ret, p.ref_asm) for p in found}) == len(found)
    kinds = {("mem" if p.args[0].endswith("]") else "int", p.loop_free) for p in found}
    assert len(kinds) >= 3, kinds  # expressions, loops and buffers all show up
