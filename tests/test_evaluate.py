"""The eval loop: replies are graded with the RL reward and summarized."""

import logging

import pytest

from oqed import evaluate, gen
from oqed.providers import MockProvider

logging.getLogger("angr").setLevel(logging.ERROR)


@pytest.fixture(scope="module")
def problems(tmp_path_factory):
    found, _ = gen.generate_problems(range(30), workers=4)
    return [p for p in found if not p.args[0].endswith("]")][:3]


def test_replies_are_graded_and_summarized(problems):
    # Echoing clang's own code is correct at speedup ~1; garbage fails to assemble.
    answers = ["<asm>\nfrobnicate eax\nret\n</asm>", "no code here"]
    p0 = problems[0]
    echo = MockProvider(answers=[f"<asm>\n{p0.ref_asm}</asm>"] + answers, seed=3)
    seen = []
    samples = evaluate.run(echo, problems, k=4, workers=2, on_sample=seen.append)
    assert len(samples) == 12 and seen == samples
    by = {s.stage for s in samples}
    assert "assemble" in by and "parse" in by
    for s in samples:
        if s.stage == "ok":
            assert s.problem == p0.name and 0.1 <= s.score < 0.6 and s.asm
    summ = evaluate.summary(samples)
    assert summ["all"]["problems"] == 3 and summ["all"]["samples"] == 12
    assert set(summ["by_source"]) == {"generated"}


def test_win_counts_problems_not_samples():
    def s(problem, speedup):
        return evaluate.Sample(problem=problem, source="x", index=0, score=0.5, stage="ok",
                               speedup=speedup, feedback="")  # fmt: skip

    summ = evaluate.summary([s("a", 1.5), s("a", 2.0), s("b", 1.0)])["all"]
    assert summ["problems_beating_O3"] == 0.5 and summ["correct"] == 1.0
    assert summ["geomean_speedup_correct"] == pytest.approx((1.5 * 2.0 * 1.0) ** (1 / 3), abs=1e-3)


def test_regrade_uses_the_stored_assembly(problems):
    p0 = problems[0]
    stale = evaluate.Sample(problem=p0.name, source=p0.source, index=0, score=0.9, stage="ok", speedup=3.0,
                            feedback="old", asm=p0.ref_asm, tokens_out=7)  # fmt: skip
    unparsed = evaluate.Sample(
        problem=p0.name, source=p0.source, index=1, score=0.0, stage="parse", feedback="x"
    )
    new, kept = evaluate.regrade([stale, unparsed], problems, workers=1)
    assert new.speedup == 1.0 and new.score == 0.1 and new.tokens_out == 7
    assert kept == unparsed
