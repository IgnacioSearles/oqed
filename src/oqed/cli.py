"""oqed command-line interface."""

from __future__ import annotations

from pathlib import Path

import typer

from . import baseline, fake, harness
from .isa import forbidden_instructions, isa_violations
from .targets import load_all, load_target
from .toolchain import DEFAULT_MARCH, DEFAULT_MCPU, ToolError, assemble, compile_to_asm

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.command("baseline")
def baseline_cmd(name: str, march: str = DEFAULT_MARCH, mcpu: str = DEFAULT_MCPU, report: bool = False):
    """Show clang and gcc -O3 output and llvm-mca estimates for one target."""
    t = load_target(name)
    for compiler in ("clang", "gcc"):
        b = baseline.compute(t, compiler, march, mcpu)
        typer.secho(
            f"== {compiler} -O3 -march={march}  (mca {mcpu}: "
            f"{b.mca.instructions} insns, {b.mca.uops} uops, "
            f"tput {b.mca.rthroughput}, lat {b.mca.latency})",
            bold=True,
        )
        typer.echo(b.asm)
        if report:
            typer.echo(b.mca.report)


@app.command()
def scout(march: str = DEFAULT_MARCH, mcpu: list[str] = typer.Option([DEFAULT_MCPU])):
    """Markdown table of compiler baselines across all targets."""
    cols = " | ".join(f"{c} {m} lat/tput" for m in mcpu for c in ("clang", "gcc"))
    typer.echo(f"| target | clang insns | gcc insns | {cols} |")
    typer.echo("|---" * (3 + 2 * len(mcpu)) + "|")
    for t in load_all():
        base = {c: baseline.compute(t, c, march, mcpu[0]) for c in ("clang", "gcc")}
        cells = []
        for m in mcpu:
            for c in ("clang", "gcc"):
                r = base[c].mca if m == mcpu[0] else baseline.compute(t, c, march, m).mca
                cells.append(f"{r.latency}/{r.rthroughput}")
        typer.echo(
            f"| {t.name} | {base['clang'].mca.instructions} | {base['gcc'].mca.instructions} | "
            + " | ".join(cells)
            + " |"
        )


@app.command("fake-run")
def fake_run(
    targets: list[str] = typer.Argument(None), candidates: int = 40, seed: int = 0, delay: float = 0.0
):
    """Write a synthetic run (real baselines, fake search) for UI development."""
    ts = [load_target(n) for n in targets] if targets else load_all()
    typer.echo(fake.generate(ts, candidates, seed, delay))


@app.command("try")
def try_cmd(name: str, asm_file: Path, march: str = DEFAULT_MARCH):
    """Check a hand-written candidate (Intel-syntax function body) against a target."""
    t = load_target(name)
    try:
        code = assemble(asm_file.read_text())
    except ToolError as e:
        typer.secho(f"assemble: {e}", fg="red")
        raise typer.Exit(1) from None
    if bad := forbidden_instructions(code) or isa_violations(code, march):
        typer.secho(f"rejected: {', '.join(bad)}", fg="red")
        raise typer.Exit(1)
    ref = {c: assemble(compile_to_asm(t, c, march)) for c in ("clang", "gcc")}
    res = harness.difftest(t, ref["clang"], code)
    if not res.passed:
        typer.secho(f"test failed: {res.reason}", fg="red")
        if res.counterexample:
            typer.echo(f"  counterexample: {res.counterexample.model_dump_json()}")
        raise typer.Exit(1)
    typer.secho(f"passed {res.inputs_tested} differential tests vs clang", fg="green")
    typer.echo("TSC ticks/call (median ± IQR), call overhead included:")
    for label, c in [("clang", ref["clang"]), ("gcc", ref["gcc"]), ("candidate", code)]:
        lat, tput = harness.measure(c, t, latency=True), harness.measure(c, t, latency=False)
        typer.echo(
            f"  {label:9}  latency {lat.median:6.2f} ± {lat.spread:.2f}"
            f"   throughput {tput.median:6.2f} ± {tput.spread:.2f}"
        )


def _print_event(e) -> None:
    fn = getattr(e, "function_id", "") or ""
    match e.type:
        case "baseline_ready":
            # The project oracle times only the project's own compiler.
            pairs = (("clang", e.clang), ("gcc", e.gcc))
            timed = [f"{c} {b.cycles.median:.2f}" for c, b in pairs if b.cycles]
            typer.secho(f"[{fn}] baseline: {', '.join(timed)}", bold=True)
        case "candidate_proposed":
            tier = "R" if e.model_tier == "reasoning" else "v"
            typer.echo(
                f"[{fn}] {e.candidate_id} {tier} {e.model} ({(e.model_ms or 0) / 1000:.1f}s): {e.explanation}"
            )
        case "candidate_rejected":
            ce = f" {e.counterexample}" if e.counterexample else ""
            typer.secho(f"[{fn}]   x {e.stage}: {e.reason}{ce}", fg="red")
        case "candidate_benchmarked":
            typer.echo(
                f"[{fn}]   {e.cycles.median:.2f} ± {e.cycles.spread:.2f} ticks "
                f"(x{e.speedup_vs_clang} vs clang, x{e.speedup_vs_gcc} vs gcc)"
            )
        case "candidate_verified":
            if e.status == "proven":
                typer.secho(f"[{fn}]   proven equivalent", fg="green")
            elif e.status == "bounded":
                typer.secho(f"[{fn}]   bounded proof: {e.reason}", fg="cyan")
            else:
                typer.secho(f"[{fn}]   tested only: {e.reason}", fg="yellow")
        case "new_best":
            typer.secho(f"[{fn}]   * new best: {e.candidate_id}", fg="green", bold=True)
        case "search_stalled":
            typer.secho(
                f"[{fn}] stalled for {e.rounds_without_improvement}; calling reasoning tier", fg="yellow"
            )
        case "search_stopped":
            typer.secho(f"[{fn}] stopped: {e.reason}", fg="yellow")
        case "run_finished":
            for name, s in e.summary.items():
                sp = (
                    f"x{s.speedup_vs_clang} vs clang, x{s.speedup_vs_gcc} vs gcc"
                    if s.best_candidate_id
                    else "no win"
                )
                typer.secho(f"{name}: {sp} ({s.status or '-'}, {s.candidates} candidates)", bold=True)
            if e.cost_usd is not None:
                typer.secho(f"model spend: ${e.cost_usd:.2f} (list-price estimate)", bold=True)


@app.command()
def search(
    targets: list[str] = typer.Argument(..., help="benchmark names"),
    volume: str = typer.Option(
        "spark-contributor", help="volume-tier model (see oqed.providers.MODELS); `spark` for demo runs"
    ),
    reasoning: str = typer.Option("wonder", help="reasoning-tier model"),
    candidates: int = 24,
    concurrency: int = 8,
    stall_after: int = 8,
    reasoning_attempts: int = 2,
    max_usd: float = typer.Option(1.0, help="stop the run once its model spend reaches this (USD)"),
    volume_effort: str = "low",
    reasoning_effort: str = "high",
    bench: str = typer.Option("inline", help="latency measurement: `inline` (asm in a loop) or `call`"),
    tricks: int = typer.Option(3, help="verified wins on similar functions shown in each prompt (0: none)"),
):
    """Run the model-guided search on one or more targets."""
    import asyncio

    from .providers import get_provider
    from .search import SearchConfig, run_search

    cfg = SearchConfig(
        candidates=candidates,
        concurrency=concurrency,
        stall_after=stall_after,
        reasoning_attempts=reasoning_attempts,
        max_usd=max_usd,
        volume_effort=volume_effort,
        reasoning_effort=reasoning_effort,
        bench=bench,
        tricks=tricks,
    )
    run_id = asyncio.run(
        run_search(
            [load_target(n) for n in targets],
            get_provider(volume),
            get_provider(reasoning),
            cfg,
            on_event=_print_event,
        )
    )
    typer.echo(f"run log: runs/{run_id}.jsonl")


@app.command("tricks")
def tricks_cmd(
    runs: list[Path] = typer.Argument(None, help="run logs (default: runs/*.jsonl and runs/demo/*.jsonl)"),
    out: Path = typer.Option(None, help="library file (default: tricks.jsonl in the repo)"),
):
    """Collect every verified win in the run logs into the trick library."""
    from . import tricks
    from .events import RUNS_DIR

    paths = runs or sorted(RUNS_DIR.glob("*.jsonl")) + sorted((RUNS_DIR / "demo").glob("*.jsonl"))
    lib = tricks.build(paths)
    tricks.save(lib, out or tricks.LIBRARY)
    for t in lib:
        sp = f"{t.speedup:.2f}x" if t.speedup else "  -  "
        typer.echo(f"  {sp:>6}  {t.status:7}  {t.project:12} {t.function:34} {t.explanation[:60]}")
    typer.echo(f"{len(lib)} tricks in {out or tricks.LIBRARY}")


@app.command("import-exebench")
def import_exebench(
    sources: list[Path] = typer.Argument(..., help="ExeBench *.jsonl.zst files, or directories of them"),
    out: Path = typer.Option(Path("data/exebench.jsonl"), help="problem set to write"),
    workers: int = typer.Option(8, help="parallel compile-and-test workers"),
):
    """Turn real C functions from ExeBench into problems (needs `gh` for licenses)."""
    from . import exebench, problems

    found, stats = exebench.import_rows(
        exebench.rows(sources), workers, license_cache=out.with_name("licenses.json")
    )
    problems.write(out, found)
    for reason, n in stats.most_common():
        typer.echo(f"  {n:7}  {reason}")
    by_split = {s: sum(p.split == s for p in found) for s in ("train", "eval")}
    typer.echo(f"{len(found)} problems in {out} ({by_split['train']} train, {by_split['eval']} eval)")


@app.command("generate")
def generate_cmd(
    count: int = typer.Option(1000, help="seeds to try (about half become problems)"),
    start: int = typer.Option(0, help="first seed"),
    out: Path = typer.Option(Path("data/generated.jsonl"), help="problem set to write"),
    workers: int = typer.Option(8, help="parallel compile-and-test workers"),
):
    """Generate random C functions as problems."""
    from . import gen, problems

    found, stats = gen.generate_problems(range(start, start + count), workers)
    problems.write(out, found)
    for reason, n in stats.most_common():
        typer.echo(f"  {n:7}  {reason}")
    typer.echo(f"{len(found)} problems in {out}")


@app.command("eval")
def eval_cmd(
    problems_file: Path = typer.Argument(..., help="problem set (JSON lines)"),
    model: str = typer.Option("gpt-oss-20b", help="a named model, or the model id at --base-url"),
    base_url: str = typer.Option(
        None, help="OpenAI-compatible endpoint (e.g. vLLM serving the trained model)"
    ),
    key_env: str = typer.Option("OPENAI_API_KEY", help="environment variable with the endpoint's key"),
    split: str = typer.Option("eval", help="train, eval, or all"),
    limit: int = typer.Option(0, help="first N problems only (0: all)"),
    samples: int = typer.Option(1, help="replies per problem"),
    effort: str = typer.Option(None, help="reasoning effort, if the model takes one"),
    prove: bool = typer.Option(False, help="run the SMT prover on every reply that beats -O3"),
    workers: int = typer.Option(8, help="parallel graders"),
    out: Path = typer.Option(None, help="graded samples (default: runs/eval-<model>-<split>.jsonl)"),
):
    """Sample a model on a problem set and grade every reply with the RL reward."""
    import json

    from . import evaluate, problems, providers

    probs = [p for p in problems.read(problems_file) if split == "all" or p.split == split]
    probs = probs[:limit] if limit else probs
    prov = providers.endpoint(model, base_url, key_env) if base_url else providers.get_provider(model)
    out = out or Path("runs") / f"eval-{model.replace('/', '_')}-{split}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w") as f:

        def log(s: evaluate.Sample) -> None:
            f.write(s.model_dump_json() + "\n")
            f.flush()

        result = evaluate.run(prov, probs, samples, effort, workers, prove, on_sample=log)
    summary = evaluate.summary(result)
    out.with_suffix(".summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    typer.echo(json.dumps(summary["all"], indent=2))
    typer.echo(f"samples in {out}")


@app.command("eval-regrade")
def eval_regrade(
    samples_file: Path = typer.Argument(..., help="graded samples from `oqed eval`"),
    problems_file: Path = typer.Argument(..., help="the problem set they were sampled on"),
    workers: int = typer.Option(4, help="parallel graders (fewer keeps timing steadier)"),
    prove: bool = typer.Option(False, help="run the SMT prover on every reply that beats -O3"),
):
    """Regrade stored samples with the current reward, rewriting them and their summary."""
    import json

    from . import evaluate, problems

    samples = [
        evaluate.Sample.model_validate_json(x) for x in samples_file.read_text().splitlines() if x.strip()
    ]
    result = evaluate.regrade(samples, problems.read(problems_file), workers, prove)
    samples_file.write_text("".join(s.model_dump_json() + "\n" for s in result))
    summary = evaluate.summary(result)
    samples_file.with_suffix(".summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    typer.echo(json.dumps(summary["all"], indent=2))


@app.command("inline-bench")
def inline_bench(
    run: str = typer.Argument(..., help="run id or path to runs/<id>.jsonl"),
    function: str = typer.Option(None, help="only this function"),
    every_winner: bool = typer.Option(False, help="every candidate that beat -O3, not just each new best"),
    march: str = DEFAULT_MARCH,
):
    """Re-measure a run's winners inlined into loops, and re-prove the compiled bytes."""
    import json

    from . import inline

    path = Path(run) if run.endswith(".jsonl") else Path("runs") / f"{run}.jsonl"
    events = [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]
    asm = {e["candidate_id"]: e["asm"] for e in events if e["type"] == "candidate_proposed"}
    call_mode = {
        e["candidate_id"]: min(e["speedup_vs_clang"], e["speedup_vs_gcc"])
        for e in events
        if e["type"] == "candidate_benchmarked"
    }
    status = {e["candidate_id"]: e["status"] for e in events if e["type"] == "candidate_verified"}
    kind = "candidate_verified" if every_winner else "new_best"
    picked = [(e["function_id"], e["candidate_id"]) for e in events if e["type"] == kind]
    picked = [p for p in picked if function in (None, p[0])]
    if not picked:
        typer.echo("no winners in this run")
        raise typer.Exit(1)

    typer.echo("speedup vs the better of clang/gcc -O3, laptop TSC ticks per element")
    typer.echo(
        f"{'candidate':28} {'call':>6} {'latency':>8} {'tput':>6} {'tput C scalar':>14}  "
        "C vectorized    proof (call)   inlined clang / gcc"
    )
    for fid, cid in picked:
        t = load_target(fid)
        try:
            res = {c: inline.measure(asm[cid], t, c, march) for c in ("clang", "gcc")}
        except (inline.NotInlinable, ToolError) as e:
            typer.secho(f"{cid:28} {call_mode.get(cid, 0):5.2f}x  not inlinable: {e}", fg="yellow")
            continue
        proofs = [inline.reverify(asm[cid], t, c, march).status for c in ("clang", "gcc")]

        best = {k: min(getattr(r, k).median for r in res.values()) for k in inline.VARIANTS}
        vec = [c for c, r in res.items() if r.ref_vectorized]
        lat = best["dep_ref"] / best["dep_cand"]
        tput, scalar = best["indep_ref"] / best["indep_cand"], best["scalar_ref"] / best["indep_cand"]
        typer.echo(
            f"{cid:28} {call_mode.get(cid, 0):5.2f}x {lat:7.2f}x {tput:5.2f}x {scalar:13.2f}x  "
            f"{', '.join(vec) or 'no':14}  {status.get(cid, '?'):13}  {' / '.join(proofs)}"
        )


def _print_scan(sc) -> None:
    targets = sc.targets
    n = len(sc.functions)
    typer.echo(f"{n} functions in the project, {len(targets)} oqed can search (search order):")
    typer.echo(f"  {'time':>6}  function{'':24} location")
    for f in targets:
        typer.echo(f"  {_pct(f.time):>6}  {f.name:<32} {f.location}")
    hot = [f for f in sc.functions if f.target is None and f.time][:8]
    if hot:
        typer.echo("busiest functions it can't search yet:")
        for f in hot:
            typer.echo(f"  {_pct(f.time):>6}  {f.name:<32} {f.skipped}")


def _pct(x: float) -> str:
    return f"{100 * x:.1f}%" if x >= 0.001 else ("<0.1%" if x > 0 else "")


@app.command()
def scan(project_dir: Path = typer.Option(Path("."), "--project", help="directory with oqed.toml")):
    """Find every function in a project oqed can search, ranked by time in the workload. Free."""
    from . import project

    _print_scan(project.scan(project.load(project_dir)))


def _target(fid: str):
    """A benchmark, or a project target from the last `oqed scan` here."""
    local = Path(".oqed/targets") / fid
    return load_target(local if local.is_dir() else fid)


def project_config() -> str:
    from .project import CONFIG

    return CONFIG


def _is_repo_url(arg: str) -> bool:
    return arg.startswith(("http://", "https://", "git@", "ssh://", "github.com/"))


def _open_project(arg: str) -> Path:
    """A project directory from a path or a git URL (cloned next to the
    current directory, or reused if already there)."""
    if not _is_repo_url(arg):
        return Path(arg).resolve()
    url = arg if "://" in arg or arg.startswith("git@") else f"https://{arg}"
    dest = Path(url.rstrip("/").removesuffix(".git").rsplit("/", 1)[-1]).resolve()
    if dest.exists():
        typer.echo(f"using {dest} (already cloned)")
    else:
        import subprocess

        typer.echo(f"cloning {url} into {dest}")
        subprocess.run(["git", "clone", "--depth", "1", url, str(dest)], check=True)
    return dest


@app.command()
def init(
    path: str = typer.Argument(".", help="project directory or git URL"),
    model: str = typer.Option(
        "spark-contributor", help="model that reads the repo and proposes the commands"
    ),
    hint: str = typer.Option("", help="anything the model should know (which program to run, ...)"),
    attempts: int = 4,
):
    """Write oqed.toml for a project: the model reads the repo and proposes how
    to build, run, test and time it; oqed runs each proposal and feeds back
    what failed."""
    import asyncio

    from .init import init as do_init
    from .providers import get_provider

    root = _open_project(path)
    spent = asyncio.run(do_init(root, get_provider(model), attempts=attempts, hint=hint))
    typer.secho(f"model spend: ${spent:.3f}", bold=True)


@app.command()
def report(
    path: str = typer.Argument(".", help="project directory"),
    runs: int = typer.Option(11, help="benchmark runs per build, alternating"),
):
    """Measure oqed.lock on the whole project: plain build vs oqed-cc build,
    same test result, benchmark medians. Writes .oqed/report.json."""
    from . import project
    from .report import report as do_report

    do_report(project.load(Path(path).resolve()), runs=runs)


@app.command()
def optimize(
    targets: list[str] = typer.Argument(
        None, help="a project (directory or git URL), or benchmark names (default: this directory)"
    ),
    from_run: str = typer.Option(None, help="take winners from this run (id or path) instead of searching"),
    lock_path: Path = typer.Option(Path("oqed.lock"), "--lock", help="lock file to write or update"),
    max_usd: float = typer.Option(1.0, help="spending cap when searching"),
    unsafe: bool = typer.Option(
        False, help="also lock winners that are only tested or bounded-proven (status `tested`, `bounded`)"
    ),
    top: int = typer.Option(
        None, help="project mode: search only the N most-called functions not yet in the lock"
    ),
    wonder: int = typer.Option(
        0,
        help="of each function's first 6 candidates, how many Muse Wonder writes (it also helps on stalls)",
    ),
    candidates: int = typer.Option(24, help="model calls per function, at most"),
    tricks: int = typer.Option(3, help="verified wins on similar functions shown in each prompt (0: none)"),
    rescan: bool = typer.Option(False, help="scan again even if nothing changed since the last scan"),
    volume: str = typer.Option("spark-contributor", help="volume-tier model (see oqed.providers.MODELS)"),
    reasoning: str = typer.Option("wonder", help="reasoning-tier model"),
    volume_effort: str = "low",
    reasoning_effort: str = "high",
):
    """Write winners to oqed.lock for oqed-cc. Given a project (a directory or
    a git URL) or nothing, optimizes that whole project: writes oqed.toml with
    `oqed init` if it has none, scans it, searches its hottest functions, locks
    the winners and measures the result (`oqed report`)."""
    import asyncio
    import json
    import os

    from . import lock
    from .events import RUNS_DIR

    project_mode = from_run is None and (
        not targets or (len(targets) == 1 and (_is_repo_url(targets[0]) or Path(targets[0]).is_dir()))
    )
    if project_mode and targets:
        root = _open_project(targets[0])
        os.chdir(root)
        targets = []
        lock_path = root / lock_path.name
    if project_mode and not Path(project_config()).exists():
        from .init import init as do_init
        from .providers import get_provider

        typer.secho("no oqed.toml here: asking the model how to build, run and time this project", bold=True)
        spent = asyncio.run(do_init(Path(".").resolve(), get_provider("spark-contributor")))
        typer.secho(f"model spend for oqed init: ${spent:.3f}", bold=True)
        max_usd -= spent

    if from_run is None:
        from . import project
        from .providers import get_provider
        from .search import SearchConfig, run_search

        scanned = None
        if targets:
            chosen = [_target(n) for n in targets]
            # In a project: the run belongs to it, as the last scan saw it.
            if Path(project.CONFIG).is_file():
                if (last := project.last_scan(project.load(Path(".")))) is not None:
                    scanned = scan_summary(last, {t.name for t in chosen}, lock_path)
        else:
            proj = project.load(Path("."))
            sc, why = (None, "--rescan") if rescan else project.fresh_scan(proj)
            if sc is None:
                typer.echo(f"scanning ({why})")
                sc = project.scan(proj)
            else:
                typer.echo("reusing the last scan: nothing changed since (--rescan to scan again)")
            _print_scan(sc)
            locked = {e.function for e in lock.load(lock_path)} if lock_path.exists() else set()
            # --top counts the functions still to search, not the ones already locked.
            todo = [f for f in sc.targets if f.function not in locked]
            chosen = [load_target(f.target) for f in todo[:top]]
            if skipped := [f.name for f in sc.targets if f.function in locked]:
                typer.echo(f"already in {lock_path}, not searched again: {', '.join(skipped)}")
            if not chosen:
                raise typer.Exit("nothing to search")
            scanned = scan_summary(sc, {t.name for t in chosen}, lock_path)
        from_run = asyncio.run(
            run_search(
                chosen,
                get_provider(volume),
                get_provider(reasoning),
                SearchConfig(
                    max_usd=max_usd,
                    first_wave_reasoning=wonder,
                    candidates=candidates,
                    tricks=tricks,
                    volume_effort=volume_effort,
                    reasoning_effort=reasoning_effort,
                ),
                on_event=_print_event,
                scanned=scanned,
            )
        )
    path = Path(from_run) if from_run.endswith(".jsonl") else RUNS_DIR / f"{from_run}.jsonl"
    if not path.exists():
        path = RUNS_DIR / "demo" / path.name
    events = [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]
    config = next(e["config"] for e in events if e["type"] == "run_started")
    if config.get("bench", "call") != "inline":
        typer.secho("note: this run measured through call/ret; speedups are not inlined numbers", fg="yellow")
    asm = {e["candidate_id"]: e["asm"] for e in events if e["type"] == "candidate_proposed"}
    status = {e["candidate_id"]: e["status"] for e in events if e["type"] == "candidate_verified"}
    bounds = {e["candidate_id"]: e.get("bound") for e in events if e["type"] == "candidate_verified"}
    bench = {e["candidate_id"]: e for e in events if e["type"] == "candidate_benchmarked"}
    best: dict[str, str] = {}
    for e in events:
        if e["type"] == "new_best":
            best[e["function_id"]] = e["candidate_id"]  # the last new best is the incumbent

    new = []
    for fid, cid in best.items():
        if targets and fid not in targets:
            continue
        st = status.get(cid)
        if st != "proven" and not (unsafe and st in ("bounded", "tested_only")):
            hint = " (--unsafe locks it)" if st in ("bounded", "tested_only") else ""
            typer.echo(f"{fid}: skipped, best candidate is {st or 'unverified'}{hint}")
            continue
        t, b = _target(fid), bench[cid]
        new.append(
            lock.LockEntry(
                function=t.function,
                args=t.args,
                ret=t.ret,
                march=config.get("march", DEFAULT_MARCH),
                asm=asm[cid],
                status={"proven": "proven", "bounded": "bounded"}.get(st, "tested"),
                bound=bounds.get(cid) if st == "bounded" else None,
                speedup=round(min(b["speedup_vs_clang"], b["speedup_vs_gcc"]), 2),
                benchmark=fid,
                run=path.stem,
                candidate=cid,
                oracle=t.oracle,
                slice_sha=t.slice_sha if t.oracle == "project" else None,
                qualified=t.qualified,
                symbol=t.symbol if t.lang == "c++" else None,
            )
        )
        flag = {"proven": "", "bounded": f", UNSAFE: proven up to {bounds.get(cid)} loop iterations"}.get(
            st, ", UNSAFE: tested only"
        )
        typer.echo(f"{fid}: {t.function} <- {cid} ({new[-1].speedup}x{flag})")
    old = lock.load(lock_path) if lock_path.exists() else []
    lock_path.write_text(lock.dumps(lock.merge(old, new)))
    typer.echo(f"wrote {len(new)} entries to {lock_path}")
    # In a project (also when given function names): measure the whole program.
    if (project_mode or Path(project_config()).exists()) and (old or new):
        from . import project
        from .events import ProjectMeasured, append_event
        from .report import report as do_report

        result = do_report(project.load(Path(".").resolve()))
        append_event(path, ProjectMeasured(run_id=path.stem, report=result))


def scan_summary(sc, chosen: set[str], lock_path: Path) -> dict:
    """ProjectScanned fields for a scan."""
    from . import lock

    entries = lock.load(lock_path) if lock_path.exists() else []
    return {
        "project": Path(".").resolve().name,
        "functions": [
            {
                "name": f.name,
                "function": f.function,
                "location": f.location,
                "time": round(f.time, 5),
                "own": round(f.own, 5),
                "skipped": f.skipped,
                "searched": f.name in chosen,
            }
            for f in sc.functions
        ],
        "locked": [
            {k: getattr(e, k) for k in ("function", "status", "speedup", "run", "candidate")} for e in entries
        ],
    }


@app.command()
def doctor():
    """Check the programs oqed runs, and say how to install the missing ones."""
    from . import doctor as d

    gone = d.missing(required_only=False)
    for t in d.TOOLS:
        mark = "!!" if t in gone and t.required else "--" if t in gone else "ok"
        print(f"{mark}  {t.name:<9} {t.why}{'' if t.required else ' (optional)'}")
    if gone:
        print(f"\n{d.install_hint(gone)}")
    raise typer.Exit(1 if d.missing() else 0)


def main() -> None:
    import sys

    from . import doctor

    if (gone := doctor.missing()) and sys.argv[1:2] not in (["doctor"], ["--help"], []):
        print("oqed needs these programs, and they aren't on your PATH:\n", file=sys.stderr)
        print(doctor.report(gone), file=sys.stderr)
        raise SystemExit(1)
    app()
