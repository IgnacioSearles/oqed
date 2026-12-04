"""The reward must never pay for wrong code, and must not be fooled by llvm-mca
reading a loop as one iteration."""

import pytest
from test_harness_memory import SUM_BODY, SUM_LOOP, write_target
from test_verify import ROUND_UP_GOOD, WRONG

from oqed import rl
from oqed.prompt import MEMORY_NOTE
from oqed.targets import load_target


def reply(*insns: str) -> str:
    body = "\n".join(insns)
    return f"<explanation>x</explanation>\n<asm>\n{body}\n</asm>"


@pytest.fixture(scope="module")
def refs():
    cache = {}

    def get(name: str):
        if name not in cache:
            t = load_target(name)
            cache[name] = (t, rl.reference(t))
        return cache[name]

    return get


def test_faster_rewrite_scores_above_correct_credit(refs):
    t, ref = refs("round_up_pow2_u32")
    g = rl.grade(t, ref, reply(*ROUND_UP_GOOD))
    assert g.stage == "ok" and g.speed_source == "measured"
    assert g.speedup > 1 and rl.CORRECT_CREDIT < g.score <= 1


def test_clang_itself_earns_only_correct_credit(refs):
    t, ref = refs("parity_u32")
    g = rl.grade(t, ref, f"<asm>\n{ref.asm}</asm>")
    assert g.stage == "ok" and g.speedup == 1.0 and g.score == rl.CORRECT_CREDIT


# The one wrong rewrite differential testing misses: only the proof catches it,
# and the proof is not part of the reward (see the module docstring).
TESTABLE_WRONG = {k: v for k, v in WRONG.items() if k != "single_input_bug"}


@pytest.mark.parametrize("case", sorted(TESTABLE_WRONG))
def test_wrong_rewrite_scores_zero(refs, case):
    name, insns = TESTABLE_WRONG[case]
    t, ref = refs(name)
    g = rl.grade(t, ref, reply(*insns))
    assert g.score == 0.0 and g.stage == "test", g.feedback


def test_counterexample_reaches_the_feedback(refs):
    t, ref = refs("avg_floor_u32")
    g = rl.grade(t, ref, reply("lea eax, [rdi + rsi]", "shr eax, 1", "ret"))
    assert "expected" in g.feedback and "got" in g.feedback


def test_no_asm_block_is_a_parse_failure(refs):
    t, ref = refs("parity_u32")
    g = rl.grade(t, ref, "I would use popcnt here.")
    assert g.score == 0.0 and g.stage == "parse"


def test_unassemblable_code_says_why(refs):
    t, ref = refs("parity_u32")
    g = rl.grade(t, ref, reply("popcnt eax, edi, ecx", "ret"))
    assert g.score == 0.0 and g.stage == "assemble" and g.feedback.startswith("assemble:")


@pytest.mark.parametrize("body", [["done:"], [".p2align 4", "done:"]])
def test_body_without_instructions_is_an_assembly_failure(refs, body):
    t, ref = refs("parity_u32")
    g = rl.grade(t, ref, reply(*body))
    assert g.score == 0.0 and g.stage == "assemble" and "no instructions" in g.feedback


def test_instruction_outside_the_target_isa_scores_zero(refs):
    t, ref = refs("parity_u32")
    # AVX-512 is not in x86-64-v3.
    g = rl.grade(t, ref, reply("vpternlogd zmm0, zmm0, zmm0, 0", "popcnt eax, edi", "and eax, 1", "ret"))
    assert g.score == 0.0 and g.stage == "isa"


def test_loop_is_timed_not_estimated(refs):
    t, ref = refs("parity_u32")
    # Correct, but a bit loop of up to 32 iterations: llvm-mca would count one.
    loop = reply(
        "xor eax, eax",
        ".Lloop:",
        "test edi, edi",
        "jz .Ldone",
        "mov ecx, edi",
        "and ecx, 1",
        "xor eax, ecx",
        "shr edi, 1",
        "jmp .Lloop",
        ".Ldone:",
        "ret",
    )
    g = rl.grade(t, ref, loop)
    assert g.stage == "ok" and g.speed_source == "measured"
    assert g.speedup < 1 and g.score == rl.CORRECT_CREDIT


@pytest.mark.parametrize(
    ("speedup", "expected"), [(0.5, 0.1), (1.0, 0.1), (2.0, 0.55), (4.0, 1.0), (9.0, 1.0)]
)
def test_score_is_log_scaled_and_capped(speedup, expected):
    assert rl.score(speedup) == pytest.approx(expected)


@pytest.fixture(scope="module")
def sum_u8(tmp_path_factory):
    t = write_target(tmp_path_factory.mktemp("sum_u8"), "sum_u8")
    return t, rl.reference(t)


def test_memory_target_is_timed(sum_u8):
    t, ref = sum_u8
    # A byte-at-a-time loop against clang's vectorized one: correct, slower.
    g = rl.grade(t, ref, reply(*SUM_LOOP, *SUM_BODY, "jne .Lloop", ".Ldone:", "ret"))
    assert g.stage == "ok" and g.speed_source == "measured"
    assert g.speedup < 1 and g.score == rl.CORRECT_CREDIT


def test_reading_past_a_buffer_scores_zero(sum_u8):
    t, ref = sum_u8
    g = rl.grade(t, ref, reply(*SUM_LOOP, *SUM_BODY, "jbe .Lloop", ".Ldone:", "ret"))
    assert g.score == 0.0 and g.stage == "test" and "crashed" in g.feedback


PARITY_WITH_CONSTANT = (
    "popcnt eax, edi",
    "and eax, dword ptr [rip + .Lone]",
    "ret",
    ".p2align 2",
    ".Lone:",
    ".long 1",
)


def test_reply_with_constant_data_is_graded(refs):
    t, ref = refs("parity_u32")
    g = rl.grade(t, ref, reply(*PARITY_WITH_CONSTANT))
    assert g.stage == "ok" and g.speedup > 1 and ".Lone:" in g.asm


def test_prompt_shows_the_code_to_beat_and_the_memory_contract(tmp_path):
    t = load_target("clamp_u8")
    ref = rl.reference(t)
    text = rl.messages(t, ref)[1]["content"]
    assert ref.asm.strip() in text and "throughput" not in text and "llvm-mca report" not in text
    assert MEMORY_NOTE not in text
    m = write_target(tmp_path, "sum_u8")
    assert MEMORY_NOTE in rl.messages(m, rl.reference(m))[1]["content"]


def test_check_tool_reports_what_grading_would():
    t = load_target("clamp_u8")
    ref = rl.reference(t)
    assert rl.check(t, ref, "frobnicate eax\nret").startswith("assemble:")
    assert rl.check(t, ref, "mov eax, edi\nret").startswith("test:")
    assert rl.check(t, ref, ref.asm).startswith("correct;")
    assert rl.AGENT_NOTE in rl.messages(t, ref, agent=True)[0]["content"]
    assert rl.AGENT_NOTE not in rl.messages(t, ref)[0]["content"]


def test_copying_the_reference_is_a_tie_when_timed(tmp_path):
    # Buffers are always timed: the reference's own code, byte for byte or with a dead nop after ret, earns
    # correctness only.
    t = write_target(tmp_path, "sum_u8")
    ref = rl.reference(t)
    for reply in (ref.asm, ref.asm + "\tnop\n"):
        g = rl.grade(t, ref, f"<asm>\n{reply}</asm>")
        assert g.speed_source == "measured" and g.speedup == 1.0 and g.score == rl.CORRECT_CREDIT


def test_agent_note_states_the_check_budget():
    assert "at most 4 times" in rl.agent_system(4) and rl.agent_system(4).startswith(rl.SYSTEM)
    assert "at most" not in rl.AGENT_NOTE


def test_analyze_explains_without_grading():
    t = load_target("clamp_u8")
    ref = rl.reference(t)
    out = rl.analyze(t, ref, ref.asm)
    assert "not the graded timing" in out and "yours:" in out and "clang -O3:" in out
    assert "Instruction Info:" in out and "Resources:" not in out
    assert rl.analyze(t, ref, "frobnicate eax\nret").startswith("assemble:")
    assert rl.analyze(t, ref, "done:").startswith("assemble:")  # no instructions


def test_agent_note_offers_analyze_only_with_its_budget():
    assert "`analyze`" in rl.agent_system(8, 4) and "at most 4 times" in rl.agent_system(8, 4)
    assert "`analyze`" not in rl.agent_system(8)
