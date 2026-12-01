# C-level: how much of the asm win survives in C?

Most winning asm candidates carry an idea you could write in C. Stage 1
hand-ports those ideas back to C, with no model calls, and measures the C
patch and the asm lock against the plain build in the same harness.

- `protobuf-c.patch`: one branch-free `varint_size` (`lzcnt`, then
  `(9 * bits + 64) >> 6`) behind `get_tag_size`, `uint32_size`, `int32_size`
  and `uint64_size`. This is the idea in all 7 lock entries. The 5
  whole-function rewrites are mostly this sizing inlined, plus an AVX2 sum for
  repeated fields and a reworked `pack` dispatcher; neither of those is ported.
  Equal to the original on every 32-bit input and on all 64-bit boundaries,
  with clang and gcc.
- `zlib.patch`: `longest_match` with the three ideas of the winning asm
  (`longest_match-016`): an 8-byte XOR + `ctz` compare, the next hash-chain
  entry loaded before the match checks, and `match_start` kept in a local.
  `crc32_z` (the lock's other entry, 1.04x) is not ported. Identical `.gz`
  output to stock zlib on 4 inputs at levels 1, 4, 6 and 9.

`run.py` builds plain, C patch (plain compiler) and asm lock (oqed-cc) from
the same tree, requires identical test output from all three, then runs them
alternately 11 times. Protobuf runs the search's workload and the five
transfer workloads; zlib runs `minigzip -9` compress + decompress. zlib's
build makes its input from its own sources, so all three builds get the plain
tree's input file (the first run missed this and compared different inputs).

    uv run python experiments/c_level/run.py ~/oqed-sweep/zlib [protobuf|zlib]

## Result (Zen 3 under WSL2, `results.json`)

Speedup over plain, faster in N of 11 runs; output identical everywhere.

| workload | clang: C | clang: asm | gcc: C | gcc: asm |
|---|---|---|---|---|
| protobuf, search workload | 1.136x, 11/11 | 1.310x, 11/11 | 1.199x, 11/11 | 1.326x, 11/11 |
| protobuf, mixed | 1.151x, 11/11 | 1.263x, 11/11 | 1.194x, 11/11 | 1.332x, 11/11 |
| protobuf, small numbers | 1.030x, 10/11 | 1.096x, 11/11 | 1.121x, 11/11 | 1.293x, 11/11 |
| protobuf, full-width numbers | 0.998x, 6/11 | 1.112x, 11/11 | 1.123x, 11/11 | 1.235x, 11/11 |
| protobuf, other schema | 1.140x, 11/11 | 1.226x, 11/11 | 1.206x, 11/11 | 1.281x, 11/11 |
| protobuf, unpack (control) | 1.070x, 11/11 | 1.063x, 10/11 | 1.017x, 10/11 | 0.991x, 4/11 |
| zlib `minigzip -9` | 1.106x, 11/11 | 1.174x, 11/11 | 1.114x, 11/11 | 1.168x, 11/11 |

**Roughly half to two thirds of the gain survives in C.** On protobuf's
search workload the C patch keeps 44% of the asm lock's gain with clang and
61% with gcc. It lands about where the lock's 2 proven entries alone did
(1.171x / 1.125x in `sweep/`), which makes sense: those two entries are this
same helper. The rest comes from the whole-function rewrites, which the
helper doesn't cover. On zlib the C `longest_match` keeps 61% (clang) and 68% (gcc) of the
lock's gain (1.11x vs 1.17x), and the lock also has `crc32_z`.

The varint idea holds under both compilers, and gcc gets more from it. The exception is clang on full-width numbers: there
the branches predict well, and the C helper gains nothing.

The unpack control runs none of the changed code but still moves 2-7%. That is
code layout, as in the transfer check, so read differences of a few percent
in the other rows as noise.

What's left for stage 2: whether a model searching in C finds the rest
(inlining across the field sizers, the `longest_match` register allocation)
or whether that part really needs asm.
