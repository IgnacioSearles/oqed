"""Evaluate a model on a problem set: sample replies to the one-shot prompt
(`rl.messages`), grade each with the reward (`rl.grade`), and summarize.

The summary is what the writeup compares between the base and the trained
model: how often a reply is correct, the mean reward, how many problems get
at least one reply faster than clang -O3, and the geometric-mean speedup of
correct replies. With `prove`, every reply that beat -O3 also goes through
the SMT prover, so wins can be reported as proven, bounded or tested only.
"""

from __future__ import annotations

import asyncio
import math
import tempfile
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from pydantic import BaseModel

from . import rl
from .problems import Problem
from .providers import Provider, ProviderError

WIN = 1.05  # a speedup this large counts as beating -O3, above measurement noise


class Sample(BaseModel):
    problem: str
    source: str
    index: int  # which of the problem's samples
    score: float
    stage: str
    speedup: float | None = None
    speed_source: str | None = None
    feedback: str
    proof: str | None = None  # verifier status, for wins when proving
    tokens_out: int = 0
    truncated: bool = False
    asm: str | None = None


def _grade_one(args: tuple[Problem, str, int, str, bool]) -> Sample:
    problem, reply, index, root, prove = args
    # One directory per sample: graders of the same problem run in parallel.
    target = problem.target(Path(root) / str(index))
    ref = rl.Reference(asm=problem.ref_asm, mca_latency=problem.mca_latency)
    try:
        g = rl.grade(target, ref, reply)
    except RuntimeError as e:  # the reference failing is a bad problem, not a bad reply
        return Sample(problem=problem.name, source=problem.source, index=index, score=0.0,
                      stage="benchmark", feedback=f"reference: {e}")  # fmt: skip
    proof = None
    if prove and g.speedup and g.speedup >= WIN and g.asm:
        from .toolchain import assemble
        from .verify import check_sync

        proof = check_sync(target, assemble(problem.ref_asm), assemble(g.asm), 120_000).status
    return Sample(
        problem=problem.name,
        source=problem.source,
        index=index,
        score=g.score,
        stage=g.stage,
        speedup=g.speedup,
        speed_source=g.speed_source,
        feedback=g.feedback,
        proof=proof,
        asm=g.asm,
    )


async def _replies(provider: Provider, problems: list[Problem], k: int, effort: str | None, root: Path):
    """Yields (problem, sample index, completion or None) as replies arrive."""

    async def one(p: Problem, i: int):
        msgs = rl.messages(p.target(root), rl.Reference(asm=p.ref_asm, mca_latency=p.mca_latency))
        try:
            return p, i, await provider.complete(msgs, effort)
        except ProviderError:
            return p, i, None

    tasks = [asyncio.create_task(one(p, i)) for p in problems for i in range(k)]
    for fut in asyncio.as_completed(tasks):
        yield await fut


def run(
    provider: Provider,
    problems: list[Problem],
    k: int = 1,
    effort: str | None = None,
    workers: int = 8,
    prove: bool = False,
    on_sample: Callable[[Sample], None] | None = None,
) -> list[Sample]:
    """`k` replies per problem, graded as they arrive."""
    out: list[Sample] = []
    with tempfile.TemporaryDirectory() as root, ProcessPoolExecutor(workers) as pool:

        async def main() -> None:
            loop = asyncio.get_running_loop()
            pending = []
            async for p, i, c in _replies(provider, problems, k, effort, Path(root)):
                if c is None:
                    s = Sample(problem=p.name, source=p.source, index=i, score=0.0, stage="parse",
                               feedback="no reply (provider error)")  # fmt: skip
                    out.append(s)
                    if on_sample:
                        on_sample(s)
                    continue
                fut = loop.run_in_executor(pool, _grade_one, (p, c.text, i, root, prove))
                pending.append((fut, c))
            for fut, c in pending:
                s = (await fut).model_copy(update={"tokens_out": c.tokens_out, "truncated": c.truncated})
                out.append(s)
                if on_sample:
                    on_sample(s)

        asyncio.run(main())
    return out


def regrade(
    samples: list[Sample], problems: list[Problem], workers: int = 8, prove: bool = False
) -> list[Sample]:
    """Grade stored samples again (after a change to the reward), from the assembly each one kept. Samples
    that never parsed keep their grade: there is nothing to regrade."""
    by_name = {p.name: p for p in problems}
    todo = [(i, s) for i, s in enumerate(samples) if s.asm is not None]
    out = list(samples)
    with tempfile.TemporaryDirectory() as root, ProcessPoolExecutor(workers) as pool:
        jobs = [(by_name[s.problem], f"<asm>\n{s.asm}</asm>", s.index, root, prove) for _, s in todo]
        for (i, old), new in zip(todo, pool.map(_grade_one, jobs), strict=True):
            out[i] = new.model_copy(update={"tokens_out": old.tokens_out, "truncated": old.truncated})
    return out


def summary(samples: list[Sample]) -> dict:
    """Headline numbers over all samples, and per problem source."""

    def stats(ss: list[Sample]) -> dict:
        if not ss:
            return {}
        problems = {s.problem for s in ss}
        correct = [s for s in ss if s.stage == "ok"]
        wins = {s.problem for s in correct if s.speedup and s.speedup >= WIN}
        speedups = [s.speedup for s in correct if s.speedup]
        out = {
            "problems": len(problems),
            "samples": len(ss),
            "correct": round(len(correct) / len(ss), 4),
            "mean_score": round(sum(s.score for s in ss) / len(ss), 4),
            "problems_beating_O3": round(len(wins) / len(problems), 4),
            "geomean_speedup_correct": (
                round(math.exp(sum(map(math.log, speedups)) / len(speedups)), 4) if speedups else None
            ),
            "truncated": round(sum(s.truncated for s in ss) / len(ss), 4),
            "failed_at": {st: sum(s.stage == st for s in ss) for st in sorted({s.stage for s in ss})},
        }
        proofs = [s.proof for s in ss if s.proof]
        if proofs:
            out["win_proofs"] = {st: proofs.count(st) for st in sorted(set(proofs))}
        return out

    by_source = {
        src: stats([s for s in samples if s.source == src]) for src in sorted({s.source for s in samples})
    }
    return {"all": stats(samples), "by_source": by_source}
