"""C-level experiment, stage 1: the ideas behind the asm wins, hand-ported back
to C, measured against the plain build and against the asm lock.

For each project, workload and compiler there are three builds of the same
tree: plain C, C with the patch applied (plain compiler), and the asm lock
through oqed-cc. All three must give the same test output; then they run
alternately, 11 times each, and both are compared to plain.

    uv run python experiments/c_level/run.py ~/oqed-sweep/zlib
    # writes experiments/c_level/results.json
"""

import json
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

from oqed import lock, project
from oqed.oracle import _run, differing_file, measure, run_test
from oqed.project import cc_env, plain_env

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
TESTBED = REPO / "projects" / "protobuf_c"
RUNS = 11

PB_SOURCES = "transfer.c protobuf-c.c telemetry.pb-c.c cover.pb-c.c"


def _protobuf_configs() -> list[tuple[str, str]]:
    """The search's own workload (bench.c size + pack) and the transfer workloads."""
    showcase = (REPO / "sweep" / "protobuf-c" / "oqed.toml").read_text()
    out = [("showcase", showcase)]
    for w in ["mixed", "small", "large", "cover", "unpack"]:
        out.append(
            (
                w,
                f'build = "$CC -O3 -march=x86-64-v3 -o pbc_transfer {PB_SOURCES}"\n'
                'run = "./pbc_transfer --check"\n'
                'test = "./pbc_transfer --check"\n'
                f'bench = "./pbc_transfer {w}"\n'
                'bench_unit = "ns/message"\n',
            )
        )
    return out


def _testbed_files() -> list[str]:
    files = subprocess.run(
        ["git", "ls-files", "."], cwd=TESTBED, capture_output=True, text=True, check=True
    ).stdout.split()
    return [f for f in files if f != lock.LOCK_NAME]


def _copy_tree(src: Path | None, dst: Path) -> None:
    if src is None:  # the protobuf testbed: only its tracked files
        dst.mkdir()
        for f in _testbed_files():
            shutil.copy(TESTBED / f, dst / f)
    else:
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns(".oqed", ".git", "oqed.lock*", "oqe_*"))
        (dst / lock.LOCK_NAME).unlink(missing_ok=True)


def _build(p: project.Project, tree: Path, env: dict) -> list[str]:
    b = _run(p.build, tree, env)
    if b.returncode != 0:
        raise RuntimeError(f"build failed in {tree.name}:\n{(b.stdout + b.stderr)[-2000:]}")
    return sorted({ln.removeprefix("oqed-cc: ") for ln in b.stderr.splitlines() if ln.startswith("oqed-cc:")})


def compare(
    name: str,
    workload: str,
    cc: str,
    src: Path | None,
    config: str,
    patch: Path,
    lock_file: Path,
    shared_input: str | None = None,
) -> dict:
    with tempfile.TemporaryDirectory(prefix="oqed-clevel-") as d:
        trees = {k: Path(d) / k for k in ("plain", "c", "asm")}
        for t in trees.values():
            _copy_tree(src, t)
            (t / project.CONFIG).write_text(f'cc = "{cc}"\n' + config)
        subprocess.run(["patch", "-s", "-p1", "-i", str(patch)], cwd=trees["c"], check=True)
        shutil.copy(lock_file, trees["asm"] / lock.LOCK_NAME)

        p = project.load(trees["plain"])
        _build(p, trees["plain"], plain_env(p))
        _build(p, trees["c"], plain_env(p))
        env = {
            **cc_env(p),
            "OQED_LOCK": str(trees["asm"] / lock.LOCK_NAME),
            "OQED_CACHE": str(Path(d) / "cc-cache"),
        }
        notes = _build(p, trees["asm"], env)
        applied = sum(": substituted" in n or ": UNSAFE" in n for n in notes)
        if shared_input:
            # zlib's build makes the workload input from its own sources, patched
            # deflate.c included: every build must compress the same bytes.
            for k in ("c", "asm"):
                shutil.copy(trees["plain"] / shared_input, trees[k] / shared_input)

        # Same exit, output and written files as plain, or the numbers don't count.
        (ref, files), (_, files2) = (
            run_test(p.test_command, trees["plain"]),
            run_test(p.test_command, trees["plain"]),
        )
        stable = {f: h for f, h in files.items() if files2.get(f) == h}
        identical = {}
        for k in ("c", "asm"):
            out, written = run_test(p.test_command, trees[k])
            identical[k] = (
                out.returncode == ref.returncode == 0
                and out.stdout == ref.stdout
                and differing_file(stable, written) is None
            )

        times: dict[str, list[float]] = {k: [] for k in trees}
        for _ in range(RUNS):
            for k, t in trees.items():
                times[k].append(measure(p, t))

    med = {k: statistics.median(v) for k, v in times.items()}
    row = {"project": name, "workload": workload, "compiler": cc, "unit": p.unit, "asm_applied": applied}
    for k in ("c", "asm"):
        row[k] = {
            "median": round(med[k], 4),
            "speedup": round(med["plain"] / med[k], 3),
            "faster_runs": sum(x < b for x, b in zip(times[k], times["plain"], strict=True)),
            "output_identical": identical[k],
        }
    row["plain"] = round(med["plain"], 4)
    row["runs"] = RUNS
    print(
        f"{name:9} {workload:9} {cc:5}  plain {row['plain']:9.2f} {p.unit}   "
        + "   ".join(
            f"{k} {row[k]['speedup']:.3f}x ({row[k]['faster_runs']}/{RUNS}"
            f"{'' if row[k]['output_identical'] else ', OUTPUT DIFFERS'})"
            for k in ("c", "asm")
        )
        + f"   asm {applied} applied",
        flush=True,
    )
    return row


def main(zlib_src: Path, only: str | None = None) -> None:
    out = HERE / "results.json"
    results = json.loads(out.read_text()) if only and out.exists() else []
    results = [r for r in results if r["project"] != only]
    for cc in ["clang", "gcc"]:
        for workload, config in _protobuf_configs() if only in (None, "protobuf") else []:
            results.append(
                compare(
                    "protobuf",
                    workload,
                    cc,
                    None,
                    config,
                    HERE / "protobuf-c.patch",
                    REPO / "sweep" / "protobuf-c" / "oqed.lock",
                )
            )
        if only in (None, "zlib"):
            results.append(
                compare(
                    "zlib",
                    "minigzip",
                    cc,
                    zlib_src,
                    (REPO / "sweep" / "zlib" / "oqed.toml").read_text(),
                    HERE / "zlib.patch",
                    REPO / "sweep" / "zlib" / "oqed.lock",
                    shared_input="oqe_input.dat",
                )
            )
    out.write_text(json.dumps(results, indent=2) + "\n")


if __name__ == "__main__":
    # optional second argument: rerun only "protobuf" or "zlib", keeping the other's rows
    main(Path(sys.argv[1]).expanduser(), sys.argv[2] if len(sys.argv) > 2 else None)
