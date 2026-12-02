"""The search loop: ask models for candidates, push each through the filter
pipeline (parse, assemble, ISA, differential test, llvm-mca estimate,
measured latency), and feed the best results and failures back into the
next prompts. When the search stalls, the reasoning tier is called.

Latency is measured inlined by default (`oqed.inline`): the candidate as an
asm statement in a loop where each result feeds the next call, against the C
compiled into the same loop by clang and gcc, in the same run. `bench="call"`
times through call/ret instead (adds ~4.7 ticks per call and can rank
candidates wrongly).

Candidates that beat -O3 and could become the best are then checked by the
SMT verifier: `proven` only when it decides equivalence for every input,
`bounded` when it proves it for every input the reference's loops finish in
a bounded number of iterations on, `tested_only` when it can't decide, and
rejected with a counterexample when it finds one. A candidate that is not
faster than a proven best skips the proof (it could not ship) and joins the
population as `tested_only`.
"""

from __future__ import annotations

import asyncio
import os
import random
import shutil
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from . import abi, fixup, harness, inline, lock, prompt, tricks
from .baseline import compute as compute_baseline
from .events import (
    RUNS_DIR,
    BaselineReady,
    CandidateBenchmarked,
    CandidateProposed,
    CandidateRejected,
    CandidateVerified,
    Cycles,
    EventLog,
    FunctionSummary,
    ModelTier,
    NewBest,
    ProjectScanned,
    ProofStatus,
    RejectStage,
    RunFinished,
    RunStarted,
    SearchStalled,
    SearchStopped,
    TimingBreakdown,
)
from .isa import forbidden_instructions, isa_violations
from .oracle import BenchLock, ProjectOracle
from .providers import Completion, ProviderError
from .targets import Target, c_signature
from .toolchain import DEFAULT_MARCH, DEFAULT_MCPU, Compiler, ToolError, assemble, mca, record_layouts
from .verify import Verifier


class Model(Protocol):
    model: str

    async def complete(
        self, messages: list[dict], effort: str | None = None, max_tokens: int = ...
    ) -> Completion: ...


@dataclass
class SearchConfig:
    candidates: int = 24  # model calls per function, at most
    concurrency: int = 8  # parallel calls per function when `waves` is off
    # Waves: a first wave in parallel; if something beats the C, smaller waves
    # that build on the best, until one doesn't improve. In past runs the first
    # few candidates found most of the gain, and functions with no win spent all
    # `candidates` finding nothing.
    waves: bool = True
    first_wave: int = 6
    first_wave_reasoning: int = 0  # of the first wave's calls, how many go to the reasoning tier
    wave: int = 3
    near_miss_margin: float = 0.03  # no win yet: one more wave only if a candidate came this close
    # Nothing correct yet (every candidate failed to assemble, broke the ABI or
    # failed the tests): this many more waves with the errors in the prompt,
    # the last one led by the reasoning tier.
    repair_waves: int = 2
    # A candidate that doesn't assemble, or breaks the calling convention, goes
    # back to the same model this many times, with each error, its line and the
    # rule it breaks.
    repairs: int = 1
    functions_in_parallel: int = 3
    stall_after: int = 8  # evaluated candidates without improvement before calling the reasoning tier
    reasoning_attempts: int = 2  # fruitless reasoning-tier calls before the function counts as converged
    volume_effort: str = "low"
    reasoning_effort: str = "high"
    population: int = 3  # candidates that beat -O3, kept as parents
    near_misses: int = 3  # correct candidates that did not beat -O3, parents until something does
    failures_shown: int = 6  # recent failures (with code) shown to the volume tier
    reasoning_failures_shown: int = 12
    tried_shown: int = 24  # one-line summaries of earlier ideas
    min_gain: float = 0.02  # a candidate must be at least 2% faster than the bar it has to beat
    verifier_workers: int = 4
    seed: int = 0  # parent selection
    max_usd: float | None = None  # stop the run once model spend reaches this
    bench: Literal["inline", "call"] = "inline"  # how latency is measured (see module docstring)
    tricks: int = 3  # verified wins on similar functions shown in each prompt (see `tricks`); 0: none
    tricks_path: str | None = None  # the trick library (default: tricks.jsonl in the repo)
    march: str = DEFAULT_MARCH
    mcpu: str = DEFAULT_MCPU


_STRENGTH = {"proven": 2, "bounded": 1, "tested_only": 0, None: -1}


def _faster(c: Cycles, bar: Cycles, min_gain: float) -> bool:
    """Faster by a margin that clears both the noise and `min_gain`."""
    return c.median < bar.median * (1 - min_gain) and c.median + c.spread / 2 < bar.median - bar.spread / 2


def _fix(asm: str, relocations: bool) -> tuple[str, list[str]]:
    """The unambiguous assembler errors fixed (see `fixup`), when it doesn't assemble as written."""
    try:
        assemble(asm, "f", relocations)
        return asm, []
    except ToolError:
        fixed, notes = fixup.fix(asm)
        return (fixed, notes) if notes else (asm, [])


def _normalize(asm: str) -> str:
    return "\n".join(" ".join(ln.lower().split()) for ln in asm.splitlines() if ln.strip())


def _args(ce: dict[str, int | str]) -> str:
    return ", ".join(f"{k}={v}" for k, v in ce.items())


def _describe_failure(stage: str, reason: str, ce: harness.Counterexample | None) -> str:
    text = f"{stage}: {reason}"
    if ce:
        at = f"{ce.where}: " if ce.where else ""
        text += f" for {_args(ce.args)} ({at}expected {ce.expected}, got {ce.got})"
        if ce.needs_upper_bits:
            text += "; it only fails when the undefined upper 32 bits of an argument are nonzero"
    return text


# Outcome wording for the "ideas already tried" list.
_TRIED = {
    "assemble": "did not assemble",
    "isa": "used a disallowed instruction",
    "estimate": "far slower by llvm-mca",
    "inline": "not inlinable",
}

COMPILERS: tuple[Compiler, ...] = ("clang", "gcc")
_UNIT = {"inline": "ticks/iteration", "call": "ticks/call"}
LATENCY_NOTE = {
    "inline": (
        "Latency is measured with the function inlined as an asm block into a loop where each "
        "result feeds the next call's first argument (TSC ticks per iteration, one xor of loop "
        "overhead included), against the C compiled into the same loop. Call and ret cost nothing "
        "here: what counts is the dependency chain from the arguments to the result. Code that "
        "touches memory or the stack cannot be inlined and is rejected."
    ),
    "call": "Latency is measured through call/ret (TSC ticks per call, call overhead included).",
}


PROJECT_NOTE = (
    "This function is part of a real project (the C above is sliced from it: the function, then "
    "the declarations it uses). Write one of two kinds of code. (1) A leaf block with no stack "
    "use (no push, pop or call, nothing relative to rsp): it becomes an inline asm block in every "
    "caller, so it saves the call; best for small functions. (2) A complete System V function: "
    "it replaces the function's symbol and callers call it. It may use the stack, call other "
    "functions of the project by name (static helpers included) or tail-call them, and must keep "
    "the ABI: preserve rbx, rbp, r12-r15, keep rsp 16-byte aligned at each call, expect "
    "caller-saved registers to be clobbered by calls. Across a call, rcx, rdx, rsi, rdi, r8-r11 "
    "and every xmm/ymm register hold garbage: keep what is needed after the call in rbx, rbp, "
    "r12-r15 (pushed on entry) or in a stack slot. rsp is 8 bytes off alignment on entry (the "
    "return address), so the pushes plus any `sub rsp` before a call must total an odd multiple "
    "of 8 (one push: aligned; two pushes: add `sub rsp, 8`); pop and free all of it before `ret` "
    "or a tail call. Either way the arguments arrive in their "
    "usual registers (pointers as 64-bit values) and the result goes in rax; the code may read and "
    "write memory through its pointer arguments and read globals by symbol name, exactly as the C "
    "does. Don't use compiler-generated labels such as .LJTI0_0 or .LCPI0_0 from the listings "
    "above: they exist only in the compiler's output. "
    "It is judged by building the project with it and running the project's tests, whose output "
    "must match the C build exactly, then by the project's benchmark: {bench} ({unit}, lower is "
    "better; the C build measures {base:.2f})."
)

MANY_ARGS_NOTE = (
    " This function takes more than 4 arguments, so write kind (2), a complete function: "
    "arguments 1-6 arrive in rdi, rsi, rdx, rcx, r8, r9 and the rest on the stack, the 7th at "
    "[rsp+8] on entry, the 8th at [rsp+16], and so on."
)


@dataclass
class _Member:
    candidate_id: str
    asm: str
    explanation: str
    cycles: Cycles
    status: ProofStatus | None = None  # None for near misses
    report: str | None = None  # llvm-mca bottleneck analysis
    # Project benchmark: speedup over the C build timed alongside it. Raw numbers
    # from different moments aren't comparable (the whole program drifts).
    paired: float | None = None

    @property
    def rank(self) -> float:
        """Lower is better."""
        return 1 / self.paired if self.paired else self.cycles.median

    def info(self) -> prompt.CandidateInfo:
        return prompt.CandidateInfo(self.asm, self.explanation, self.cycles.median, status=self.status)


@dataclass
class Budget:
    """Model spend across the whole run. A call starts only when its worst-case
    cost (a reply using all of max_tokens) fits under the cap next to the
    worst cases of the calls in flight, so the cap is never exceeded."""

    limit: float | None = None
    spent: float = 0.0
    reserved: float = 0.0  # worst-case cost of the calls in flight
    unpriced: int = 0  # calls to models with no known price; the cap can't count them

    def reserve(self, worst: float | None) -> bool:
        """Claim a call's worst-case cost; False when it might not fit."""
        w = worst or 0.0
        if self.limit is not None and self.spent + self.reserved + w > self.limit:
            return False
        self.reserved += w
        return True

    def add(self, cost: float | None, reserved: float | None = None) -> None:
        self.reserved -= reserved or 0.0
        if cost is None:
            self.unpriced += 1
        else:
            self.spent += cost

    @property
    def exhausted(self) -> bool:
        return self.limit is not None and self.spent >= self.limit


@dataclass
class _Clock:
    harness_ms: float = 0.0
    verifier_ms: float = 0.0


@dataclass
class FunctionSearch:
    target: Target
    volume: Model
    reasoning: Model
    config: SearchConfig
    log: EventLog
    bench_lock: BenchLock
    verifier: Verifier
    best: list[_Member] = field(default_factory=list)  # beat -O3; best[0] is the incumbent
    near: list[_Member] = field(default_factory=list)  # correct, measured, not faster than -O3
    seen: set[str] = field(default_factory=set)
    seen_code: set[bytes] = field(default_factory=set)
    stall: int = 0
    proposed: int = 0
    reasoning_in_flight: bool = False
    reasoning_since_best: int = 0
    reasoning_unaffordable: bool = False  # a reasoning-tier reply no longer fits under the cap
    done: bool = False
    budget: Budget = field(default_factory=Budget)
    spent: float = 0.0  # this function's share
    oracle: ProjectOracle | None = None  # judges targets that touch memory (target.oracle == "project")
    library: list = field(default_factory=list)  # the trick library

    def __post_init__(self) -> None:
        cfg = self.config
        self.chosen = tricks.similar(self.target.c_source, self.target.function, self.library, cfg.tricks)
        self.failures: deque = deque(maxlen=max(cfg.failures_shown, cfg.reasoning_failures_shown))
        self.tried: deque[str] = deque(maxlen=cfg.tried_shown)
        self.rng = random.Random(f"{cfg.seed}:{self.target.name}")

    def emit(self, event_cls, **kw) -> None:
        self.log.emit(event_cls(run_id=self.log.run_id, function_id=self.target.name, **kw))

    async def _measure(self, code: bytes) -> Cycles:
        async with self.bench_lock:
            return await asyncio.to_thread(harness.measure, code, self.target, True)

    async def _measure_inline(self, asm: str) -> dict[Compiler, inline.InlineResult]:
        """Build with both compilers in parallel, then time one at a time."""
        t, march = self.target, self.config.march
        async with self.bench_lock.shared():
            built = await asyncio.gather(
                *(asyncio.to_thread(inline.build, asm, t, c, march) for c in COMPILERS),
                return_exceptions=True,
            )
        if errs := [b for b in built if isinstance(b, BaseException)]:
            for b in built:
                if isinstance(b, inline.Built):
                    shutil.rmtree(b.dir, ignore_errors=True)
            raise errs[0]
        async with self.bench_lock:
            return {b.compiler: await asyncio.to_thread(inline.run, b) for b in built}

    @property
    def bench(self) -> Literal["inline", "call"]:
        # An inlined block can't be handed buffers in the harness's arena.
        return "call" if self.target.has_memory else self.config.bench

    async def _latency(self, asm: str, code: bytes) -> tuple[Cycles, dict[Compiler, Cycles]]:
        """The candidate's latency and the C's per compiler. Inlined, the C is
        timed in the same run, so both see the same machine state."""
        if self.bench == "call":
            return await self._measure(code), self.base_cycles
        res = await self._measure_inline(asm)
        cand = min((r.dep_cand for r in res.values()), key=lambda c: c.median)
        return cand, {c: r.dep_ref for c, r in res.items()}

    async def _setup_project(self) -> None:
        """Baselines for a target judged by the project oracle: the compilers'
        listings for the prompt, and the project's benchmark on the C build."""
        t, cfg, o = self.target, self.config, self.oracle
        assert o is not None
        computed = await asyncio.gather(
            *(asyncio.to_thread(compute_baseline, t, c, cfg.march, cfg.mcpu) for c in COMPILERS)
        )
        bases = dict(zip(COMPILERS, computed, strict=True))
        self.unit = o.project.unit
        base = await o.baseline(self.bench_lock)
        self.base_cycles = {c: base for c in COMPILERS}
        events = {}
        for c, b in bases.items():
            e = b.to_event()
            e.cycles = base if c == o.project.cc else None
            events[c] = e
        self.emit(
            BaselineReady,
            source=t.c_source,
            signature=c_signature(t),
            tricks=self._tricks_info(),
            unit=self.unit,
            **events,
        )
        note = PROJECT_NOTE.format(
            bench=o.project.bench or f"CPU time of `{o.project.run}`", unit=self.unit, base=base.median
        )
        if len(t.args) > len(inline.CONSTRAINT):
            note += MANY_ARGS_NOTE
        if layouts := record_layouts(t):
            note += f"\n\nThe layout of the types above, as both compilers lay them out:\n```\n{layouts}\n```"
        self.context = (
            prompt.target_context(
                t,
                [
                    prompt.BaselineInfo(c, b.asm, b.mca.latency, b.mca.rthroughput, None)
                    for c, b in bases.items()
                ],
                bases["clang"].mca.report,
                note,
            )
            + self._tricks_section()
        )

    async def setup(self) -> None:
        if self.oracle is not None:
            await self._setup_project()
            return
        t, cfg = self.target, self.config
        # With their constant pools: vectorized output reads splats and masks,
        # and must run alone in the harness.
        computed = await asyncio.gather(
            *(asyncio.to_thread(compute_baseline, t, c, cfg.march, cfg.mcpu, True) for c in COMPILERS)
        )
        bases = dict(zip(COMPILERS, computed, strict=True))
        self.ref_code = assemble(bases["clang"].asm)
        self.unit = _UNIT[self.bench]
        if self.bench == "call":
            self.base_cycles = {c: await self._measure(assemble(b.asm)) for c, b in bases.items()}
        else:
            # The program times the C on its own; the compiler's asm is just a placeholder candidate.
            res = await self._measure_inline(bases["clang"].asm)
            self.base_cycles = {c: r.dep_ref for c, r in res.items()}
        # llvm-mca ignores branches, so its latency for branchy baselines is
        # optimistic. The estimate stage only drops clearly worse candidates;
        # the measurement decides.
        self.mca_ceiling = 1.5 * max(b.mca.latency for b in bases.values())
        events = {}
        for c, b in bases.items():
            e = b.to_event()
            e.cycles = self.base_cycles[c]
            events[c] = e
        self.emit(
            BaselineReady, source=t.c_source, signature=c_signature(t), tricks=self._tricks_info(), **events
        )
        self.context = (
            prompt.target_context(
                t,
                [
                    prompt.BaselineInfo(
                        c, b.asm, b.mca.latency, b.mca.rthroughput, self.base_cycles[c].median
                    )
                    for c, b in bases.items()
                ],
                bases["clang"].mca.report,
                LATENCY_NOTE[self.bench],
            )
            + self._tricks_section()
        )

    def _tricks_section(self) -> str:
        section = tricks.prompt_section(self.chosen)
        return f"\n\n{section}" if section else ""

    def _tricks_info(self) -> list[dict]:
        return [
            {
                "id": t.id,
                "function": t.function,
                "project": t.project,
                "explanation": t.explanation,
                "status": t.status,
                "speedup": t.speedup,
                "similarity": round(score, 3),
            }
            for t, score in self.chosen
        ]

    def _pool(self) -> list[_Member]:
        """Parents, fastest first. The incumbent is proven-first (it is what
        ships), but a faster tested-only candidate is the better parent."""
        return sorted(self.best, key=lambda m: m.cycles.median) if self.best else self.near

    def _pick_parent(self) -> int | None:
        """Rank-weighted choice from the pool: the fastest most often, the
        others often enough to keep alternative lines alive."""
        pool = self._pool()
        if not pool:
            return None
        return self.rng.choices(range(len(pool)), weights=[len(pool) - i for i in range(len(pool))])[0]

    def _messages(self, reasoning: bool, n: int) -> tuple[list[dict], str | None]:
        cfg = self.config
        fails = [prompt.CandidateInfo(a, e, failure=f) for a, e, f in self.failures]
        parent = None if reasoning else self._pick_parent()
        state = prompt.SearchState(
            best=[b.info() for b in self._pool()] if self.best else [],
            near=[b.info() for b in self.near],
            failures=fails[-(cfg.reasoning_failures_shown if reasoning else cfg.failures_shown) :],
            tried=list(self.tried),
            parent=parent,
            hint=prompt.HINTS[n % len(prompt.HINTS)],
            best_report=self._pool()[0].report if self.best else None,
        )
        pool = self._pool()
        # Reasoning-tier calls see the whole population; record the fastest as their parent.
        parent_id = pool[parent or 0].candidate_id if pool else None
        return prompt.build_messages(self.context, prompt.search_state(state, reasoning)), parent_id

    async def worker(self) -> None:
        cfg = self.config
        while not self.done and self.proposed < cfg.candidates:
            tier: ModelTier = "volume"
            if self.budget.exhausted:
                self.stop(f"spending cap reached: ${self.budget.spent:.2f} of ${self.budget.limit:.2f}")
                return
            # Checked even while a reasoning call is in flight: it can take minutes, and the
            # volume tier would otherwise spend the whole budget repeating itself meanwhile.
            # The in-flight call still finishes and can still win.
            if self.stall >= cfg.stall_after and self.reasoning_since_best >= cfg.reasoning_attempts:
                self.stop(
                    f"no improvement after {self.reasoning_since_best} reasoning-tier attempts "
                    f"and {self.stall} further candidates"
                )
                return
            can_reason = not self.reasoning_in_flight and not self.reasoning_unaffordable
            if self.stall >= cfg.stall_after and can_reason:
                tier = "reasoning"
                self.emit(SearchStalled, rounds_without_improvement=self.stall)
                self.stall = 0
                self.reasoning_in_flight = True
                self.reasoning_since_best += 1
            self.proposed += 1
            started = False
            try:
                started = await self.one(self.proposed, tier)
            finally:
                if tier == "reasoning":
                    self.reasoning_in_flight = False
            if not started:
                self.proposed -= 1
                if tier == "volume":
                    spent = self.budget.spent
                    self.stop(f"spending cap reached: ${spent:.2f} spent, the next call might not fit")
                    return
                # Count the attempt so a stalled search can still converge without it.
                self.reasoning_unaffordable = True
                self.reasoning_since_best = cfg.reasoning_attempts

    async def run(self) -> None:
        """Search this function: waves (the default), or free-running workers."""
        cfg = self.config
        if not cfg.waves:
            async with asyncio.TaskGroup() as tg:
                for _ in range(cfg.concurrency):
                    tg.create_task(self.worker())
            return
        size, waves, escalated, repairs = cfg.first_wave, 0, False, 0
        while not self.done:
            if self.proposed >= cfg.candidates:
                self.stop(f"reached the limit of {cfg.candidates} candidates")
                return
            incumbent = self.best[0].candidate_id if self.best else None
            n = min(size, cfg.candidates - self.proposed)
            tiers: list[ModelTier] = ["volume"] * n
            if escalated:
                tiers[0] = "reasoning"
            if waves == 0 and not self.reasoning_unaffordable:
                tiers[: cfg.first_wave_reasoning] = ["reasoning"] * min(cfg.first_wave_reasoning, n)
            started = await asyncio.gather(*(self._slot(t) for t in tiers))
            waves += 1
            if not all(started) and self.budget.exhausted or not any(started):
                self.stop(
                    f"spending cap reached: ${self.budget.spent:.2f} spent, the next call might not fit"
                )
                return
            if not self.best:
                bar = min(c.median for c in self.base_cycles.values())
                close = self.near and self.near[0].cycles.median <= bar * (1 + cfg.near_miss_margin)
                if waves == 1 and close:
                    size = cfg.wave
                    continue
                if not self.near and repairs < cfg.repair_waves:
                    repairs += 1
                    size = cfg.wave
                    escalated = repairs == cfg.repair_waves and not self.reasoning_unaffordable
                    continue
                self.stop(f"nothing beat the C in {self.proposed} candidates")
                return
            if self.best[0].candidate_id != incumbent:
                size, escalated = cfg.wave, False
                continue
            # A wave without improvement: once, hand over to the reasoning tier if it fits.
            if (
                not escalated
                and not self.reasoning_unaffordable
                and self.reasoning_since_best < cfg.reasoning_attempts
            ):
                self.emit(SearchStalled, rounds_without_improvement=self.stall)
                self.reasoning_since_best += 1
                size, escalated = cfg.wave, True
                continue
            self.stop(f"no improvement in the last wave ({self.proposed} candidates)")

    async def _slot(self, tier: ModelTier) -> bool:
        """One call in a wave. False when it did not fit under the spending cap."""
        self.proposed += 1
        if await self.one(self.proposed, tier):
            return True
        self.proposed -= 1
        if tier == "reasoning":
            self.reasoning_unaffordable = True
            return True  # the volume calls in the wave still count
        return False

    def stop(self, reason: str) -> None:
        if not self.done:
            self.done = True
            self.emit(SearchStopped, reason=reason, candidates=self.proposed)

    async def one(self, n: int, tier: ModelTier, repair: tuple[list, str, str, int] | None = None) -> bool:
        """Propose and evaluate one candidate; False when the call would not fit under the cap.
        `repair`: (messages, reply, request, attempt) of a candidate that didn't
        assemble or broke the ABI, to ask the same model to fix it."""
        cfg = self.config
        model = self.reasoning if tier == "reasoning" else self.volume
        effort = cfg.reasoning_effort if tier == "reasoning" else cfg.volume_effort
        if repair is None:
            messages, parent = self._messages(tier == "reasoning", n)
            cid = f"{self.target.name}-{n:03d}"
        else:
            earlier, reply, request, attempt = repair
            parent = f"{self.target.name}-{n:03d}" + "r" * (attempt - 1)
            cid = parent + "r"
            messages = [
                *earlier,
                {"role": "assistant", "content": reply},
                {"role": "user", "content": request},
            ]
        worst = model.worst_cost(messages) if hasattr(model, "worst_cost") else None
        if not self.budget.reserve(worst):
            left = (self.budget.limit or 0) - self.budget.spent - self.budget.reserved
            print(
                f"[{self.target.name}] {model.model} not called: a reply could cost ${worst:.2f}, "
                f"${max(left, 0):.2f} is left under the cap"
            )
            return False
        t_start = time.perf_counter()
        try:
            comp = await model.complete(messages, effort=effort)
        except ProviderError as e:
            self.budget.add(0.0, reserved=worst)
            print(f"[{self.target.name}] model call failed: {e}")
            return True
        self.budget.add(comp.cost_usd, reserved=worst)
        self.spent += comp.cost_usd or 0.0
        clock = _Clock()
        request = None
        try:
            request = await self._evaluate(cid, parent, tier, comp, clock)
        finally:
            total = (time.perf_counter() - t_start) * 1000
            self.emit(
                TimingBreakdown,
                model_ms=comp.model_ms,
                harness_ms=clock.harness_ms,
                verifier_ms=clock.verifier_ms,
                orchestrator_ms=max(0.0, total - comp.model_ms - clock.harness_ms - clock.verifier_ms),
            )
        attempt = repair[3] if repair else 0
        if request and attempt < cfg.repairs and not self.done:
            await self.one(n, tier, (messages, comp.text, request, attempt + 1))
        return True

    async def _evaluate(
        self, cid: str, parent: str | None, tier: ModelTier, comp: Completion, clock: _Clock
    ) -> str | None:
        """Judge one reply. Returns a request to fix it when it didn't assemble or broke the ABI."""
        cfg = self.config

        def reject(stage: RejectStage, reason: str, asm: str, expl: str, ce=None, tried: str | None = None):
            self.emit(
                CandidateRejected,
                candidate_id=cid,
                stage=stage,
                reason=reason,
                counterexample=ce.args if ce else None,
            )
            if stage not in ("duplicate", "benchmark"):
                self.failures.append((asm, expl, _describe_failure(stage, reason, ce)))
            if stage != "duplicate":
                self.tried.append(f"{expl or '(no explanation)'} -> {tried or _TRIED.get(stage, stage)}")
            self.stall += 1

        try:
            expl, asm = prompt.parse_reply(comp.text, self.target.function)
        except prompt.ParseError as e:
            self._propose(cid, parent, tier, comp, comp.text[-2000:], "")
            reason = "ran out of output tokens while reasoning" if comp.truncated else str(e)
            self.emit(CandidateRejected, candidate_id=cid, stage="parse", reason=reason)
            self.stall += 1
            return
        fixed, fixes = await asyncio.to_thread(_fix, asm, self.oracle is not None)
        if fixes:
            print(f"[{self.target.name}] {cid}: fixed {'; '.join(fixes)}")
            expl = (expl + " " if expl else "") + f"[oqed fixed: {'; '.join(fixes)}]"
            asm = fixed
        self._propose(cid, parent, tier, comp, asm, expl)

        key = _normalize(asm)
        if key in self.seen:
            reject("duplicate", "same code as an earlier candidate", asm, expl)
            return
        self.seen.add(key)

        t0 = time.perf_counter()
        try:
            code = await asyncio.to_thread(assemble, asm, "f", self.oracle is not None)
        except ToolError as e:
            clock.harness_ms += (time.perf_counter() - t0) * 1000
            errs = await asyncio.to_thread(fixup.errors, asm)
            detail = "; ".join(x.describe() for x in errs[:4]) or str(e).splitlines()[-1].split("Error: ")[-1]
            reject("assemble", detail, asm, expl)
            problems = "\n".join(f"- {x.describe()}" for x in errs[:8]) or detail
            return (
                f"That doesn't assemble:\n{problems}\n\nFix these lines (keep the rest of the idea) "
                "and reply with the whole function in the same format."
            )
        # Different spelling, same bytes (hex vs decimal immediates, aliases).
        # Not with relocations: references to different symbols assemble alike.
        if code in self.seen_code and self.oracle is None:
            clock.harness_ms += (time.perf_counter() - t0) * 1000
            reject("duplicate", "same machine code as an earlier candidate", asm, expl)
            return
        self.seen_code.add(code)
        if bad := forbidden_instructions(code) or isa_violations(code, cfg.march):
            clock.harness_ms += (time.perf_counter() - t0) * 1000
            reject("isa", "not allowed: " + ", ".join(bad), asm, expl)
            return
        if self.oracle is not None:
            return await self._evaluate_project(cid, asm, expl, code, clock, reject)
        res = await asyncio.to_thread(harness.difftest, self.target, self.ref_code, code)
        clock.harness_ms += (time.perf_counter() - t0) * 1000
        if not res.passed:
            ce = res.counterexample
            reject("test", res.reason, asm, expl, ce, tried=f"wrong for {_args(ce.args)}" if ce else "wrong")
            return

        try:
            est = await asyncio.to_thread(mca, asm, self.target, cfg.mcpu)
        except ToolError:
            est = None  # llvm-mca can't parse some asm gas takes; the estimate is only a filter
        # Through a pointer llvm-mca has no latency chain, and loops over a
        # buffer are counted once: no estimate to filter by.
        if est is not None and est.latency > self.mca_ceiling and not self.target.has_memory:
            reject(
                "estimate",
                f"llvm-mca latency {est.latency}, far above -O3 (ceiling {self.mca_ceiling})",
                asm,
                expl,
            )
            return

        t0 = time.perf_counter()
        try:
            cyc, refs = await self._latency(asm, code)
        except inline.NotInlinable as e:
            reject("inline", f"not inlinable: {e}", asm, expl)
            return
        except inline.Mismatch as e:
            reject("inline", str(e), asm, expl, tried="wrong once inlined")
            return
        except ToolError as e:
            reject("inline", f"does not compile as inline asm: {str(e)[:300]}", asm, expl)
            return
        finally:
            clock.harness_ms += (time.perf_counter() - t0) * 1000
        bar = min(refs.values(), key=lambda c: c.median)
        self.emit(
            CandidateBenchmarked,
            candidate_id=cid,
            cycles=cyc,
            mca_latency=est.latency if est else None,
            mca_rthroughput=est.rthroughput if est else None,
            speedup_vs_clang=round(refs["clang"].median / cyc.median, 3),
            speedup_vs_gcc=round(refs["gcc"].median / cyc.median, 3),
        )

        if not _faster(cyc, bar, cfg.min_gain):
            slower = f"{cyc.median:.2f} {self.unit}, not faster than -O3 ({bar.median:.2f})"
            reject("benchmark", slower, asm, expl, tried=f"correct but {slower}")
            self.near = sorted([*self.near, _Member(cid, asm, expl, cyc)], key=lambda m: m.cycles.median)[
                : cfg.near_misses
            ]
            return

        # Listed before the proof: proofs can take a while, and meanwhile other
        # calls should know this idea is taken.
        self.tried.append(f"{expl or '(no explanation)'} -> beats -O3 at {cyc.median:.2f} {self.unit}")
        # Proofs are the expensive stage, so only candidates that could become
        # the best get one: nothing beats a proven incumbent without being faster.
        inc = self.best[0] if self.best else None
        if inc is not None and inc.status == "proven" and not _faster(cyc, inc.cycles, 0.0):
            reason = f"proof skipped: not faster than the proven best ({inc.cycles.median:.2f} {self.unit})"
            self.emit(CandidateVerified, candidate_id=cid, status="tested_only", reason=reason)
            self.best[1:] = sorted(
                [*self.best[1:], _Member(cid, asm, expl, cyc, "tested_only", est and est.report)],
                key=lambda b: b.cycles.median,
            )
            del self.best[cfg.population :]
            self.stall += 1
            return
        v = await self.verifier.check_async(self.target, self.ref_code, code)
        clock.verifier_ms = v.elapsed_ms
        if v.status == "not_equivalent":
            self.emit(
                CandidateRejected,
                candidate_id=cid,
                stage="verify",
                reason=v.reason,
                counterexample=v.counterexample,
            )
            args = _args(v.counterexample or {})
            self.failures.append((asm, expl, f"verify: SMT proof found a counterexample: {args}: {v.reason}"))
            self.tried.append(f"{expl or '(no explanation)'} -> wrong for {args} (found by the SMT proof)")
            self.stall += 1
            return
        status: ProofStatus = {"equivalent": "proven", "bounded": "bounded"}.get(v.status, "tested_only")
        self.emit(CandidateVerified, candidate_id=cid, status=status, reason=v.reason or None, bound=v.bound)
        self._accept(_Member(cid, asm, expl, cyc, status, est and est.report))

    async def _evaluate_project(
        self, cid: str, asm: str, expl: str, code: bytes, clock: _Clock, reject
    ) -> str | None:
        """Judge a candidate with the project oracle: substitute it, build, test, time.
        Returns a request to fix it when it breaks the calling convention."""
        t, cfg, o = self.target, self.config, self.oracle
        assert o is not None
        # Inline asm or a whole function of its own: oqed-cc decides when it
        # substitutes. A whole function must follow the calling convention,
        # which the project's tests may not notice it breaking.
        if inline.needs_function(asm, len(t.args)) and (bad := abi.violations(asm)):
            why = "breaks the calling convention: " + "; ".join(bad[:3])
            reject("abi", why, asm, expl, tried="breaks the ABI")
            problems = "\n".join(f"- {b}" for b in bad[:8])
            return (
                f"That breaks the System V calling convention:\n{problems}\n\nFix these (keep the rest "
                "of the idea) and reply with the whole function in the same format."
            )
        entry = lock.LockEntry(
            function=t.function,
            args=t.args,
            ret=t.ret,
            march=cfg.march,
            asm=asm,
            status="tested",
            speedup=1.0,
            benchmark=t.name,
            run=self.log.run_id,
            candidate=cid,
            oracle="project",
            slice_sha=t.slice_sha,
            qualified=t.qualified,
            symbol=t.symbol if t.lang == "c++" else None,
        )
        t0 = time.perf_counter()
        try:
            v, cyc, base, won = await o.evaluate(entry, self.bench_lock)
        finally:
            clock.harness_ms += (time.perf_counter() - t0) * 1000
        if not v.ok:
            reject(
                v.stage, v.reason, asm, expl, tried="fails the project's tests" if v.stage == "test" else None
            )
            return
        assert cyc is not None and base is not None
        try:
            est = await asyncio.to_thread(mca, asm, t, cfg.mcpu)
            lat, thr, report = est.latency, est.rthroughput, est.report
        except ToolError:
            lat, thr, report = 0.0, 0.0, ""
        speedup = round(base.median / cyc.median, 3)
        self.emit(
            CandidateBenchmarked,
            candidate_id=cid,
            cycles=cyc,
            mca_latency=lat,
            mca_rthroughput=thr,
            speedup_vs_clang=speedup,
            speedup_vs_gcc=speedup,
            baseline=base,
        )
        # Paired runs: the sign test is the noise check (each series' spread
        # includes the machine's drift, which the pairing cancels), plus the
        # minimum gain on the medians.
        if not (won and cyc.median < base.median * (1 - cfg.min_gain)):
            slower = f"{cyc.median:.2f} {self.unit}, not faster than the C build ({base.median:.2f})"
            if won is False and cyc.median < base.median:
                slower += ", not in enough of the paired runs"
            reject("benchmark", slower, asm, expl, tried=f"passes the tests but {slower}")
            self.near = sorted([*self.near, _Member(cid, asm, expl, cyc)], key=lambda m: m.cycles.median)[
                : cfg.near_misses
            ]
            return
        self.tried.append(f"{expl or '(no explanation)'} -> passes the tests, {cyc.median:.2f} {self.unit}")
        reason = "judged by the project's tests and benchmark; no proof for code that touches memory yet"
        self.emit(CandidateVerified, candidate_id=cid, status="tested_only", reason=reason)
        self._accept(_Member(cid, asm, expl, cyc, "tested_only", report, paired=speedup))

    def _accept(self, entry: _Member) -> None:
        """Add a correct, faster-than-C candidate to the population."""
        cfg, cid, cyc, status = self.config, entry.candidate_id, entry.cycles, entry.status
        # Proven beats bounded beats tested-only. Otherwise the incumbent
        # stays best unless beaten by more than the noise; other candidates
        # only join the population.
        inc = self.best[0] if self.best else None
        if (
            inc is None
            or _STRENGTH[status] > _STRENGTH[inc.status]
            or (
                status == inc.status
                and (
                    entry.paired > inc.paired * 1.01
                    if entry.paired and inc.paired
                    else _faster(cyc, inc.cycles, 0.0)
                )
            )
        ):
            self.best.insert(0, entry)
            self.emit(NewBest, candidate_id=cid)
            self.stall = 0
            self.reasoning_since_best = 0
        else:
            self.best[1:] = sorted([*self.best[1:], entry], key=lambda b: b.rank)
            self.stall += 1
        del self.best[cfg.population :]

    def _propose(self, cid, parent, tier, comp: Completion, asm: str, expl: str) -> None:
        self.emit(
            CandidateProposed,
            candidate_id=cid,
            parent_id=parent,
            model_tier=tier,
            model=comp.model,
            asm=asm,
            explanation=expl,
            model_ms=round(comp.model_ms, 1),
            tokens_in=comp.tokens_in,
            tokens_out=comp.tokens_out,
            cost_usd=round(comp.cost_usd, 5) if comp.cost_usd is not None else None,
        )

    def summary(self) -> FunctionSummary:
        b = self.best[0] if self.best else None

        def vs(c: Compiler) -> float | None:
            if b is None:
                return None
            return b.paired or round(self.base_cycles[c].median / b.cycles.median, 3)

        return FunctionSummary(
            best_candidate_id=b.candidate_id if b else None,
            status=b.status if b else None,
            speedup_vs_clang=vs("clang"),
            speedup_vs_gcc=vs("gcc"),
            candidates=self.proposed,
            cost_usd=round(self.spent, 4),
        )


async def run_search(
    targets: list[Target],
    volume: Model,
    reasoning: Model,
    config: SearchConfig,
    run_id: str | None = None,
    on_event=None,
    runs_dir: Path = RUNS_DIR,
    scanned: dict | None = None,
) -> str:
    """`scanned`: a whole-project run's ProjectScanned fields, logged after RunStarted."""
    run_id = run_id or f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
    bench_lock = BenchLock()
    verifier = Verifier(workers=config.verifier_workers)
    summary: dict[str, FunctionSummary] = {}
    budget = Budget(config.max_usd)
    oracles: dict[str, ProjectOracle] = {}
    library = (
        tricks.load(Path(config.tricks_path) if config.tricks_path else tricks.LIBRARY)
        if config.tricks
        else []
    )
    for t in targets:
        if t.oracle == "project" and t.project and t.project not in oracles:
            from .project import load as load_project

            # One build tree per concurrent candidate build, up to the cores available.
            trees = min(
                os.cpu_count() or 1, config.functions_in_parallel * config.wave if config.waves else 3
            )
            o = ProjectOracle(load_project(Path(t.project)), workers=max(trees, 1))
            await asyncio.to_thread(o.setup)
            oracles[t.project] = o
    with EventLog(run_id, runs_dir) as log:
        if on_event:
            log.listeners.append(on_event)
        log.emit(
            RunStarted(
                run_id=run_id,
                functions=[t.name for t in targets],
                models={"volume": volume.model, "reasoning": reasoning.model},
                config={k: v for k, v in vars(config).items()},
            )
        )
        if scanned is not None:
            log.emit(ProjectScanned(run_id=run_id, **scanned))
        # Several functions at once (in the given order, so the hottest start
        # first). They share the spending cap and take turns at the benchmark.
        slots = asyncio.Semaphore(config.functions_in_parallel if config.waves else 1)

        async def search_one(t: Target) -> None:
            async with slots:
                if budget.exhausted:
                    print(f"[{t.name}] skipped: spending cap reached (${budget.spent:.2f})")
                    return
                oracle = oracles.get(t.project or "") if t.oracle == "project" else None
                fs = FunctionSearch(
                    t,
                    volume,
                    reasoning,
                    config,
                    log,
                    bench_lock,
                    verifier,
                    budget=budget,
                    oracle=oracle,
                    library=library,
                )
                await fs.setup()
                await fs.run()
                summary[t.name] = fs.summary()

        async with asyncio.TaskGroup() as tg:
            for t in targets:
                tg.create_task(search_one(t))
        summary = {t.name: summary[t.name] for t in targets if t.name in summary}
        if budget.unpriced:
            print(f"note: {budget.unpriced} calls to models without a known price are not in the spend total")
        log.emit(RunFinished(run_id=run_id, summary=summary, cost_usd=round(budget.spent, 4)))
    verifier.close()
    for o in oracles.values():
        o.close()
    return run_id
