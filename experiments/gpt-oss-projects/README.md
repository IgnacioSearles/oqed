# Base and RL-trained gpt-oss-20b on real projects

I wanted to know if the RL training I did for the Halo competition (oqed-zero) carries over from the
dataset's small functions to real code. So I pointed `oqed optimize` at protobuf-c, zlib and cJSON with three
models, each one on both tiers. Base is `unsloth/gpt-oss-20b-BF16`. Run3 is the model I submitted,
`neich-cereales/oqed-zero-gpt-oss-20b`. Run4, `neich-cereales/oqed-zero-gpt-oss-20b-run4`, is run3 trained
for 25 more steps with the `analyze` tool and bigger budgets.

Short answer: on big functions nobody wins. On small hot functions run3 found the only proven win, a
branchless `get_tag_size` in protobuf-c that is 1.19x faster than clang -O3. Run4 found nothing.

## Setup

The model ran on one A100 80GB on NVIDIA Brev, served by vLLM with the same flags as the RL eval
(`serve.sh`). oqed ran on my laptop, a Ryzen 9 5900HS under WSL2, through an ssh tunnel, so every build, test, proof and benchmark ran on
the same machine as the earlier Muse runs in `sweep/`. Each model got a fresh copy of each project with no
lock. Both tiers were the same model at medium reasoning effort, the effort it was trained at. The trick
library was off (`--tricks 0`), because it holds Muse's wins on these exact functions and would give the
answer away.

`run.sh` runs one model, `report.sh` measures the locks on the whole program, and `runs.txt` lists the run logs.

## The hottest functions

I searched zlib's top 3 functions and protobuf-c's top 6 with 12 candidates each, base against run4, one run
each. `longest_match` is 88% of zlib's run time and `get_packed_size` is 44% of protobuf-c's.

| | base | run4 |
|---|---|---|
| answers | 149 | 151 |
| passed the project test | 2 | 1 |
| best correct | `longest_match` 1.007x | `longest_match` 1.015x |
| wins (2% or more) | 0 | 0 |
| median time per answer | 94 s | 44 s |
| ABI violations | 26 | 8 |

These functions run from 300 to over 1,000 instructions, and most answers didn't assemble or failed the
round trip. Muse's 1.17x (zlib) and 1.27x (protobuf-c) came from a much stronger model with more tries.

This round found a bug in oqed. For a big function the prompt carried llvm-mca's whole report, 300k
characters for `get_packed_size`, past gpt-oss's 131k-token context, so every call for it failed. The prompt
now keeps the report's summary when the report is too long (1559de1). I reran this round after the fix.

## Small hot functions

The second round took functions under about 90 instructions, which is closer to what the RL run trained
on. That gave 9 in protobuf-c and 6 in cJSON, with up to 24 candidates each and 35 minutes per project.

protobuf-c, correct answers over all answers and the best correct speedup against clang:

| function | base | run3 | run4 |
|---|---|---|---|
| `uint64_size` | 0/22 | 0/19 | 0/19 |
| `uint32_pack` | 5/22, **1.022x** | 11/20, **1.032x** | 1/11, 0.962x |
| `unlabeled_field_pack` | 1/13, 0.893x | 1/13, 0.948x | 1/9, 0.889x |
| `unlabeled_field_get_packed_size` | 1/8, 0.884x | 0/21 | 1/11, 0.868x |
| `tag_pack` | 2/12, **1.032x** | 4/13, 1.001x | 1/13, 0.997x |
| `prefixed_message_pack` | 1/18, 0.968x | 0/24 | 1/16, 0.955x |
| `zigzag64` | 2/9, 1.000x | 1/9, 1.000x | 4/9, 1.001x |
| `get_tag_size` | 0/6 | 2/13, **1.194x, proven** | 1/9, 0.474x |
| `uint32_size` | 0/1 | 1/8, 0.502x | 1/14, 0.512x |
| all | 12/111 (11%) | 20/140 (14%) | 11/111 (10%) |

Bold is a win oqed locked. Base and run3 both hit the 35-minute limit, and base got only 6 tries at
`get_tag_size` against run3's 13, so that row isn't an even match. Run4 answered faster and stopped early on
most functions because nothing came close.

Whole program, plain clang build against the oqed-cc build, 11 alternating runs, output identical:

| locks | result |
|---|---|
| base (`tag_pack`, `uint32_pack`, both tested only) | 1.005x, faster in 7 of 11 runs |
| run3 (`get_tag_size` proven, `uint32_pack` tested only) | 1.023x, faster in 8 of 11 runs |

These functions are a small share of the program, so a couple of percent is what a win here can give.

Run3's `get_tag_size`. Clang compiles the if-chain to compares and branches; run3 starts at 5 and subtracts
one for each threshold the number is under, with no branch. The prover says it returns the same value for
every input.

```asm
mov     eax, 5
cmp     edi, 16
sbb     rax, 0
cmp     edi, 2048
sbb     rax, 0
cmp     edi, 262144
sbb     rax, 0
cmp     edi, 33554432
sbb     rax, 0
ret
```

cJSON: base and run4 found no win in the 6 functions. A few run4 candidates timed above clang
(1.14x on `buffer_skip_whitespace`, 1.055x on `parse_number`), but the cJSON benchmark swings by up to 20% between
runs and none won the paired timing. Run3 didn't get a cJSON turn before the GPU credit ran out.

## What I take from it

RL helped where the training data looks like the target: small, self-contained functions. Run3 was right
more often than base (14% against 11%) and found the one proven win. On big functions none of the three
models gets close. Run4 is worse than run3 here as in the held-out eval: its training rewarded correct code
in most steps and speed in few, so it learned to answer short and safe, and a call-through wrapper is the
safest answer of all.

One run per model and round, so the per-function counts are small numbers.
