"""Importing ExeBench rows: what is kept, how pointers get their lengths, and
what is dropped and why."""

import logging

import pytest

from oqed import exebench

logging.getLogger("angr").setLevel(logging.ERROR)


def row(func_def: str, fname: str, path: str = "alice/lib/src/a.c", deps: str = "") -> dict:
    return {"path": path, "fname": fname, "func_def": func_def, "real_deps": deps, "ref": "main"}


POPCOUNT = (
    "static inline int pop(unsigned int x)\n{\n  int c = 0;\n"
    "  while (x) { c += x & 1; x >>= 1; }\n  return c;\n}"
)
SUM = (
    "long sum(const int *v, int n) { long s = 0; for (int i = 0; i < n; i++) s += (long)v[i] * 3; return s; }"
)


def test_integer_function_is_kept_with_its_head_made_external(tmp_path):
    p = exebench.convert(row(POPCOUNT, "pop"), tmp_path)
    assert not isinstance(p, str), p
    assert p.args == ["u32"] and p.ret == "i32" and not p.loop_free
    assert "int pop(unsigned int x)" in p.c_source and "static" not in p.c_source
    assert p.origin == "alice/lib/src/a.c@main" and p.ref_asm


def test_pointer_takes_its_length_from_an_argument_named_like_one(tmp_path):
    p = exebench.convert(row(SUM, "sum"), tmp_path)
    assert not isinstance(p, str), p
    assert p.args == ["i32[b]", "i32"] and p.ret == "i64"


def test_pointer_without_a_length_is_one_element(tmp_path):
    src = "void bump(unsigned short *p, int k) { *p = (unsigned short)(*p * 7 + k); }"
    p = exebench.convert(row(src, "bump"), tmp_path)
    assert not isinstance(p, str), p
    assert p.args == ["u16[1]", "i32"] and p.ret == "void"


@pytest.mark.parametrize(
    ("src", "fname", "deps", "why"),
    [
        ("int f(int x) { return g(x) * 3 + x; }", "f", "int g(int);", "calls or globals"),
        ("int f(int x) { return t[x & 7] + x; }", "f", "extern int t[8];", "calls or globals"),
        # The index is not a length: a[i] runs off the one-element buffer.
        ("int f(int *a, int i) { return a[i * 64] * 5 + i; }", "f", "", "crashes"),
        ("int band(int a, int b) { return a & b; }", "band", "", "trivial"),
        ("double f(double x) { return x * 2; }", "f", "", "argument types"),
        ("void f(int a, int b) { (void)a; (void)b; }", "f", "", "no result"),
        ("int main(void) { return 0; }", "main", "", "argument count"),
    ],
)
def test_dropped(tmp_path, src, fname, deps, why):
    assert exebench.convert(row(src, fname, deps=deps), tmp_path) == why


def test_import_deduplicates_and_keeps_permissive_licenses(monkeypatch):
    rows = [
        row(POPCOUNT, "pop", "alice/lib/a.c"),
        row(POPCOUNT.replace("pop", "popcnt"), "popcnt", "bob/tools/b.c"),  # same code
        row(SUM, "sum", "carol/gpl/c.c"),
    ]
    found = {"alice/lib": "MIT", "bob/tools": "MIT", "carol/gpl": "GPL-3.0"}
    monkeypatch.setattr(exebench, "licenses", lambda repos, cache=None: {r: found[r] for r in repos})
    problems, stats = exebench.import_rows(rows, workers=2)
    assert [p.function for p in problems] == ["pop"] and problems[0].license == "MIT"
    assert stats["duplicate"] == 1 and stats["license"] == 1 and stats["kept"] == 1


def test_split_is_by_repository():
    assert exebench.split_of("alice/lib") == exebench.split_of("alice/lib")
    splits = {exebench.split_of(f"u{i}/r") for i in range(100)}
    assert splits == {"train", "eval"}


def test_problem_round_trips_as_a_target(tmp_path):
    p = exebench.convert(row(SUM, "sum"), tmp_path / "work")
    t = p.target(tmp_path / "out")
    assert t.args == p.args and t.function == "sum" and t.has_memory
