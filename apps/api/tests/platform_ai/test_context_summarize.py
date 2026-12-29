"""Transcript summarization tests for apps/api/src/realmock/platform/capabilities/ai/context/summarize.py.

Covers: provenance/previous-summary/transcript/usage helpers, _summarize_transcript
overflow/empty/error paths and compact_with_summary threshold/cooldown/force/report branches.

Conventions: no real network (LLM faked via _FakeLLM); asyncio_mode=auto.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from realmock.platform.capabilities.ai.agent.working_memory import WorkingMemory
from realmock.platform.capabilities.ai.context import summarize as sum_mod
from realmock.platform.capabilities.ai.context.options import CompactionOptions
from realmock.platform.capabilities.ai.llm.usage import UsageAccumulator


def test_provenance_roundtrip_and_clamps() -> None:
    t = sum_mod.format_provenance(
        version=0,
        backup_session_id=9,
        fork_point=-3,
        focus="f" * 100,
        before=-1,
        after=5,
        base=2,
    )
    assert t.startswith("[provenance v=1 backup_session=9 fork_point=0 focus=")
    parsed = sum_mod.parse_provenance(f"notes\n{t}")
    assert parsed["v"] == 1 and parsed["backup_session"] == 9
    assert parsed["fork_point"] == 0 and parsed["base"] == 2
    assert sum_mod.parse_provenance("no trailer") == {}
    assert "v" not in sum_mod.parse_provenance("x [provenance v=abc before=1]")
    assert "before" in sum_mod.parse_provenance("x [provenance v=1 before=2]")

    class _Boom:
        __bool__ = lambda self: True  # noqa: E731

        def __str__(self) -> str:
            raise RuntimeError("boom")

    assert sum_mod.parse_provenance(_Boom()) == {}  # type: ignore[arg-type]
    assert sum_mod.strip_provenance(f"body\n{t}") == "body"
    assert sum_mod.strip_provenance("plain") == "plain"


def test_previous_summary_helpers() -> None:
    sys_msgs = [
        {"role": "system", "content": "rules"},
        {"role": "system", "content": "[Session summary] old\n[provenance v=3 base=4]"},
    ]
    assert sum_mod._previous_summary_text(sys_msgs) == "old"
    assert sum_mod._previous_summary_text([{"role": "system", "content": "x"}]) == ""
    kept = sum_mod._without_prior_summaries(sys_msgs)
    assert [m["content"] for m in kept] == ["rules"]
    tracked = [
        {"role": "system", "content": "rules"},
        {"role": "system", "content": "[Conversation Minutes] old\n[provenance v=3 base=4]"},
    ]
    assert sum_mod._previous_summary_base(tracked) == 4
    assert sum_mod._previous_summary_version(tracked) == 3
    assert sum_mod._previous_summary_base([{"role": "system", "content": "x"}]) is None
    assert sum_mod._previous_summary_version([{"role": "system", "content": "x"}]) == 0


def test_transcript_lines_images_and_clips() -> None:
    lines = sum_mod._transcript_lines(
        [
            {"role": "user", "content": [{"image_url": {"url": "u"}}]},
            {"role": "user", "content": [{"text": "hi"}, {"image_url": {"url": "u"}}]},
            {"role": "user", "content": ""},
            {"role": "user", "content": "y" * 500},
        ]
    )
    assert lines[0].endswith("[1 image(s) shared, content not textual]")
    assert lines[1].endswith("[+1 image(s)]")
    assert len(lines) == 3
    assert lines[2].endswith("…")
    assert sum_mod._count_images("x") == 0
    assert sum_mod._count_images([{"image_url": "u"}, {"text": "t"}]) == 1


def test_transcript_clips_by_role() -> None:
    """Conclusions-dense messages get bigger budgets than user prose."""
    lines = sum_mod._transcript_lines(
        [
            {"role": "user", "content": "u" * 400},
            {"role": "assistant", "content": "a" * 400},
            {"role": "tool", "content": "t" * 400},
        ]
    )
    assert lines[0].endswith("…")
    assert len(lines[0]) == len("user: ") + 199 + 1, "user prose clips at 200"
    assert "a" * 400 in lines[1], "assistant conclusions survive at 500 chars"
    assert "t" * 400 in lines[2], "tool observations survive at 1200 chars"


def test_usage_snapshot_and_delta() -> None:
    llm = SimpleNamespace(usage=UsageAccumulator(prompt_tokens=3, completion_tokens=1))
    assert sum_mod._usage_snapshot(llm)["prompt_tokens"] == 3
    assert sum_mod._usage_snapshot(SimpleNamespace()) == {}
    bad = SimpleNamespace(
        usage=SimpleNamespace(to_dict=lambda: (_ for _ in ()).throw(RuntimeError("x")))
    )
    assert sum_mod._usage_snapshot(bad) == {}
    odd = SimpleNamespace(usage=SimpleNamespace(to_dict=lambda: {"a": 1, "b": "x"}))
    assert sum_mod._usage_snapshot(odd) == {"a": 1}
    assert sum_mod._usage_delta(llm, {"prompt_tokens": 1, "gone": 5}) == {
        "prompt_tokens": 2,
        "completion_tokens": 1,
    }


class _FakeLLM:
    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.calls: list[tuple[Any, Any]] = []
        self.usage = UsageAccumulator()

    async def chat(self, messages: Any, **kw: Any) -> str:
        self.calls.append((messages, kw))
        self.usage.billed_responses += 1
        self.usage.prompt_tokens += 10
        self.usage.completion_tokens += 5
        item = self.script.pop(0) if self.script else "S"
        if isinstance(item, Exception):
            raise item
        return item


@pytest.mark.asyncio
async def test_compact_force_snaps_to_protected_pair() -> None:
    """Manual /compact folds to the latest turn, but a keep_tool_pair boundary
    (an open paused-dialog call awaiting its answer) pulls the split back so
    the declaration and its sibling result stay in the verbatim tail instead
    of being folded into the summary."""
    big = "w" * 150
    msgs = [
        {"role": "user", "content": "old question " + big},
        {"role": "assistant", "content": "old answer " + big},
        {"role": "user", "content": "task"},
    ] + [
        {
            "role": "assistant",
            "content": "",
            "keep_tool_pair": True,
            "ask_pending": True,
            "tool_calls": [
                {"id": "c1", "function": {"name": "ask_user", "arguments": "{}"}},
                {"id": "sib", "function": {"name": "take_note", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "sib", "content": "sibling result"},
        {"role": "assistant", "content": "waiting line"},
    ]
    llm = _FakeLLM(["[Conversation Minutes] folded"])
    out = await sum_mod.compact_with_summary(msgs, 100, llm=llm, force=True, keep_recent=2)
    pending_rows = [m for m in out if m.get("ask_pending")]
    assert len(pending_rows) == 1, "open call survives manual fold"
    assert any(
        isinstance(tc, dict) and tc.get("id") == "c1"
        for tc in pending_rows[0].get("tool_calls") or []
    ), "the surviving declaration keeps its open call id"
    assert any(m.get("role") == "tool" and m.get("tool_call_id") == "sib" for m in out), (
        "sibling result stays paired"
    )
    assert any("Minutes" in str(m.get("content")) for m in out), "the summary itself lands"


def _long_messages(n: int, size: int = 150) -> list[dict[str, Any]]:
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i} " + "w" * size}
        for i in range(n)
    ]


@pytest.mark.asyncio
async def test_summarize_transcript_overflow_folds_earliest_by_count() -> None:
    llm = _FakeLLM(["S"] * 6)
    report: dict[str, Any] = {}
    out = await sum_mod._summarize_transcript(
        llm,
        "OLD",
        _long_messages(400, 20),
        CompactionOptions(),
        prefix_blocks=["SYS"],
        report=report,
    )
    assert out == "S"
    assert len(llm.calls) == 6  # 7 chunks → earliest folded, max 6 calls
    first_prompt = llm.calls[0][0][0]["content"]
    assert "Earliest 60 conversation snippets folded by count only" in first_prompt
    assert "OLD" in first_prompt  # prior chains forward
    assert llm.calls[0][1]["system"] == "SYS"
    assert report["prompt_tokens"] == 60
    assert report["completion_tokens"] == 30
    assert report["latency_ms"] > 0


@pytest.mark.asyncio
async def test_summarize_transcript_empty_summary_breaks_and_focus() -> None:
    llm = _FakeLLM([""])
    out = await sum_mod._summarize_transcript(
        llm,
        "PRIOR",
        _long_messages(3, 10),
        CompactionOptions(directive="FOCUS"),
    )
    assert out == ""  # empty model reply clears the running summary and stops chaining
    assert "FOCUS" in llm.calls[0][0][0]["content"]
    llm2 = _FakeLLM(["S2"])
    out2 = await sum_mod._summarize_transcript(
        llm2,
        "",
        _long_messages(3, 10),
        CompactionOptions(),
        default_focus="DF",
    )
    assert out2 == "S2"
    assert "DF" in llm2.calls[0][0][0]["content"]


@pytest.mark.asyncio
async def test_summarize_transcript_report_errors_swallowed() -> None:
    class _GetBoom(dict):  # type: ignore[type-arg]
        def get(self, key: Any, default: Any = None) -> Any:  # type: ignore[override]
            raise RuntimeError("boom")

    llm = _FakeLLM(["S"])
    out = await sum_mod._summarize_transcript(
        llm,
        "",
        _long_messages(3, 10),
        CompactionOptions(),
        report=_GetBoom(),
    )
    assert out == "S"


@pytest.mark.asyncio
async def test_compact_below_threshold_unchanged() -> None:
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
    llm = _FakeLLM(["S"])
    assert await sum_mod.compact_with_summary(msgs, 100000, llm=llm) == msgs
    assert llm.calls == []
    assert await sum_mod.compact_with_summary(msgs, 100000, threshold=5, llm=llm) == msgs


@pytest.mark.asyncio
async def test_compact_cooldown_skips_refold() -> None:
    sys_sum = {
        "role": "system",
        "content": "[Conversation Minutes] old notes "
        + "n" * 200
        + "\n"
        + sum_mod.format_provenance(version=1, before=100, after=60, base=2),
    }
    msgs = [sys_sum, {"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]
    llm = _FakeLLM(["S"])
    out = await sum_mod.compact_with_summary(msgs, 100, llm=llm)
    assert out == msgs  # 0 fresh turns since base=2 and window not urgent
    assert llm.calls == []


@pytest.mark.asyncio
async def test_compact_tiny_omitted_not_worth_folding() -> None:
    msgs = [{"role": "system", "content": "s"}] + [
        {"role": "user", "content": "hi"} for _ in range(6)
    ]
    llm = _FakeLLM(["S"])
    out = await sum_mod.compact_with_summary(msgs, 100, llm=llm, keep_recent=2)
    assert out == msgs
    assert llm.calls == []


@pytest.mark.asyncio
async def test_compact_keep_from_invalid_pins_to_zero() -> None:
    msgs = [{"role": "system", "content": "s"}] + _long_messages(4, 60)
    llm = _FakeLLM(["NOTE"])
    report: dict[str, Any] = {}
    out = await sum_mod.compact_with_summary(
        msgs,
        100,
        llm=llm,
        force=True,
        keep_from="oops",
        report=report,  # type: ignore[arg-type]
    )
    # Invalid pin → pinned=0 → whole history stays verbatim, nothing to omit.
    assert out == msgs
    assert llm.calls == []
    assert report["kept_from"] == 1


@pytest.mark.asyncio
async def test_compact_report_kept_from_fallback_to_length() -> None:
    # The tail starts inside a run of tool rows and is advanced past them, so
    # the kept list is empty and the scan falls back to the message count.
    msgs = [
        {"role": "assistant", "content": "first tool answer", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "r1"},
        {"role": "tool", "tool_call_id": "c1", "content": "r2"},
        {"role": "tool", "tool_call_id": "c2", "content": "r2"},
    ]
    report: dict[str, Any] = {}
    out = await sum_mod.compact_with_summary(msgs, 100, llm=None, force=True, report=report)
    assert report["kept_from"] == len(msgs)
    assert len(out) == 1  # only the rule digest block; every row was omitted


@pytest.mark.asyncio
async def test_compact_report_kept_from_equality_hit() -> None:
    # The rebuilt head is a fresh dict, but an identical plain assistant turn
    # exists: identity misses, equality hits and pins its index.
    msgs = [
        {"role": "assistant", "content": "SAME"},
        {"role": "assistant", "content": "SAME", "tool_calls": [{"id": "c"}]},
        {"role": "tool", "tool_call_id": "c", "content": "r"},
        {"role": "user", "content": "next"},
    ]
    report: dict[str, Any] = {}
    out = await sum_mod.compact_with_summary(msgs, 20, llm=None, keep_recent=3, report=report)
    assert report["kept_from"] == 0
    assert len(out) == 3


@pytest.mark.asyncio
async def test_compact_report_exception_swallowed() -> None:
    class _EqBoom(dict):  # type: ignore[type-arg]
        def __eq__(self, other: Any) -> bool:
            raise RuntimeError("boom")

    hostile = _EqBoom(role="assistant", content="SAME")
    msgs = [
        hostile,
        {"role": "assistant", "content": "SAME", "tool_calls": [{"id": "c1"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "r1"},
        {"role": "user", "content": "next"},
    ]
    report: dict[str, Any] = {}
    out = await sum_mod.compact_with_summary(msgs, 100, llm=None, keep_recent=3, report=report)
    assert "kept_from" not in report  # equality scan hit the hostile entry → swallowed
    assert out  # the compacted list still returns


@pytest.mark.asyncio
async def test_compact_llm_success_with_memory_and_provenance() -> None:
    mem = WorkingMemory()
    llm = _FakeLLM(["NOTE"])
    report: dict[str, Any] = {}
    msgs = [{"role": "system", "content": "rules"}] + _long_messages(6, 60)
    out = await sum_mod.compact_with_summary(
        msgs,
        100,
        memory=mem,
        llm=llm,
        force=True,
        report=report,
        provenance={"backup_session_id": 9, "fork_point": 2},
    )
    block = next(m for m in out if str(m.get("content")).startswith("[Conversation Minutes]"))
    assert "NOTE" in str(block["content"])
    assert "backup_session=9 fork_point=2" in str(block["content"])
    assert "base=2" in str(block["content"])
    assert mem.notes and "Earlier dialogue summary" in mem.notes[0]
    assert report["kept_from"] == 5
    assert report["prompt_tokens"] == 10


@pytest.mark.asyncio
async def test_compact_growing_summary_keeps_original() -> None:
    msgs = [{"role": "system", "content": "s"}] + _long_messages(10, 130)
    llm = _FakeLLM(["N" * 2000])  # summary costs more than the fold saves
    out = await sum_mod.compact_with_summary(msgs, 100, llm=llm, keep_recent=4)
    assert out == msgs
    assert len(llm.calls) == 1


@pytest.mark.asyncio
async def test_compact_force_failure_raises_but_auto_falls_back() -> None:
    msgs = [{"role": "system", "content": "s"}] + _long_messages(12, 150)
    with pytest.raises(RuntimeError, match="down"):
        await sum_mod.compact_with_summary(
            msgs,
            100,
            llm=_FakeLLM([RuntimeError("down")]),
            force=True,
            keep_recent=4,
        )
    out = await sum_mod.compact_with_summary(
        msgs,
        100,
        llm=_FakeLLM([RuntimeError("down")]),
        keep_recent=4,
    )
    body = next(m for m in out if str(m.get("content")).startswith("[Context compression]"))
    assert "12" not in str(body) or "omitted" in str(body)
    assert "User demands" in str(body)
    assert "[provenance" in str(body)


@pytest.mark.asyncio
async def test_rule_fallback_chains_prior_minutes_and_supersedes() -> None:
    """A rule fallback retains the previous minutes' facts in one new block,
    records a tracked provenance base, and does not stack old summary blocks."""
    msgs = [
        {"role": "system", "content": "rules"},
        {
            "role": "system",
            "content": "[Conversation Minutes] KEEP THIS FACT\n[provenance v=2 base=1]",
        },
    ] + _long_messages(12, 150)
    out = await sum_mod.compact_with_summary(
        msgs, 100, llm=_FakeLLM([RuntimeError("down")]), keep_recent=4
    )
    blocks = [
        m
        for m in out
        if m.get("role") == "system"
        and (
            str(m.get("content", "")).startswith("[Context compression]")
            or str(m.get("content", "")).startswith("[Conversation Minutes]")
        )
    ]
    assert len(blocks) == 1, "old summary blocks are superseded, not stacked"
    content = str(blocks[0]["content"])
    assert "KEEP THIS FACT" in content
    parsed = sum_mod.parse_provenance(content)
    assert parsed["v"] == 3
    assert parsed["base"] == 4
    assert sum_mod._previous_summary_base(out) == 4


def _parallel_tool_round_history(rounds: int) -> list[dict[str, Any]]:
    """Resume-review-shaped history: one user overview, then rounds of one
    assistant(tool_calls) followed by two tool results (parallel tools)."""
    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": "RESUME_OVERVIEW " + "x" * 400},
    ]
    for i in range(rounds):
        msgs.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"c{i}a",
                        "type": "function",
                        "function": {"name": "web_search", "arguments": "{}"},
                    },
                    {
                        "id": f"c{i}b",
                        "type": "function",
                        "function": {"name": "github_get_repo", "arguments": "{}"},
                    },
                ],
            }
        )
        msgs.append({"role": "tool", "tool_call_id": f"c{i}a", "content": "A" * 300})
        msgs.append({"role": "tool", "tool_call_id": f"c{i}b", "content": "B" * 300})
    return msgs


def _assert_protocol_paired(out: list[dict[str, Any]]) -> None:
    """Every tool result must directly follow its assistant(tool_calls) pair;
    the verbatim tail must not open with an orphan tool message."""
    non_system = [m for m in out if m.get("role") != "system"]
    assert non_system[0]["role"] != "tool"
    open_ids: set[str] = set()
    for m in out:
        if m.get("role") == "assistant":
            open_ids = {str(tc.get("id")) for tc in m.get("tool_calls") or []}
        elif m.get("role") == "tool":
            assert m.get("tool_call_id") in open_ids, (
                "tool result severed from its assistant tool_calls"
            )


@pytest.mark.asyncio
async def test_compact_split_never_severs_tool_pairs() -> None:
    # A fold boundary landing mid-pair used to open the verbatim tail with an
    # orphan tool result — providers reject that shape with a hard 400 on
    # every later round. The boundary must walk forward to pair safety.
    msgs = _parallel_tool_round_history(16)
    out = await sum_mod.compact_with_summary(msgs, 200, llm=None, keep_recent=32)
    assert any(str(m.get("content")).startswith("[Context compression]") for m in out)
    _assert_protocol_paired(out)
