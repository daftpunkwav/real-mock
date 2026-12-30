"""Prep tool registry and agent-state unit tests (no network, no LLM).

Covers ``realmock.domains.prep.agents.tools`` dispatch branches, the
``tool_exec`` failure paths, ``PrepAgent`` corrupt-message recovery, and the
create/history HTTP behavior that the stream tests do not exercise.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from realmock.asgi import app
from realmock.domains.prep.agents import tools as prep_tools
from realmock.domains.prep.agents.agent import PrepAgent
from realmock.domains.prep.agents.tool_exec import build_execute_callback
from realmock.domains.prep.agents.tools.basic import company_info as company_info_tool
from realmock.domains.prep.agents.tools.basic import web_search as web_search_tool
from realmock.domains.prep.models import PrepSession
from realmock.platform.capabilities.ai.agent import WorkingMemory
from realmock.platform.core.session_auth import new_access_token

_LOCAL_TOOL_NAMES = frozenset({"web_search", "company_info", "quiz", "take_note"})
_GITHUB_TOOL_NAMES = frozenset(
    {
        "github_list_repos",
        "github_get_readme",
        "github_get_repo",
        "github_list_commits",
        "github_get_user",
        "github_get_file",
    }
)
_PROFILE_RESUME_NAMES = frozenset(
    {
        "profile_list_sections",
        "profile_get_section",
        "resume_overview",
        "resume_get_section",
    }
)
_MEMORY_TOOL_NAMES = frozenset(
    {
        "memory_list_tags",
        "memory_list_summaries",
        "memory_get_detail",
        "memory_write",
    }
)


def _memory() -> WorkingMemory:
    return WorkingMemory()


def _agent(messages: str = "[]") -> PrepAgent:
    session = PrepSession(
        access_token="test-token",
        status="active",
        messages=messages,
        target_company="",
    )
    return PrepAgent(session, SimpleNamespace(context_window=8000))


# --- Registry shape ---


def test_registry_contains_local_and_github_tools() -> None:
    assert _LOCAL_TOOL_NAMES <= set(prep_tools.TOOL_REGISTRY)
    assert _GITHUB_TOOL_NAMES <= set(prep_tools.TOOL_REGISTRY)
    assert _MEMORY_TOOL_NAMES <= set(prep_tools.TOOL_REGISTRY)
    # Profile/resume tools are appended to the model-facing definitions only,
    # they are not part of the local dispatch registry.
    assert not (_PROFILE_RESUME_NAMES & set(prep_tools.TOOL_REGISTRY))


def test_tool_definitions_are_valid_openai_schema() -> None:
    defs = prep_tools.PREP_TOOL_DEFINITIONS
    names = [d["function"]["name"] for d in defs]
    assert len(names) == len(set(names)), "tool definition names must be unique"
    for d in defs:
        assert d["type"] == "function"
        fn = d["function"]
        assert fn["name"] and fn["description"]
        assert fn["parameters"].get("type") == "object"
    assert _LOCAL_TOOL_NAMES | _GITHUB_TOOL_NAMES | _PROFILE_RESUME_NAMES <= set(names)


# --- execute_prep_tool dispatch ---


async def test_unknown_tool_returns_observation() -> None:
    text, hits = await prep_tools.execute_prep_tool("nope", {}, _memory())
    assert text == "Unknown tool: nope"
    assert hits == []


async def test_non_dict_args_are_parsed() -> None:
    memory = _memory()
    text, hits = await prep_tools.execute_prep_tool(
        "quiz", '{"question": "Q?", "type": "open"}', memory
    )
    assert "Q?" in text
    assert hits == []
    assert memory.pending_quiz == "open:Q?"


async def test_quiz_records_pending_question() -> None:
    memory = _memory()
    text, hits = await prep_tools.execute_prep_tool(
        "quiz", {"question": "Explain Raft.", "type": "choice"}, memory
    )
    assert "Explain Raft." in text and "(choice)" in text
    assert hits == []
    assert memory.pending_quiz == "choice:Explain Raft."


async def test_take_note_missing_content_records_nothing() -> None:
    memory = _memory()
    text, hits = await prep_tools.execute_prep_tool(
        "take_note", {"kind": "note", "content": "   "}, memory
    )
    assert text == "take_note missing content; nothing recorded."
    assert hits == []
    assert memory.notes == []


async def test_take_note_routes_weak_points() -> None:
    memory = _memory()
    text, _ = await prep_tools.execute_prep_tool(
        "take_note", {"kind": "weak_point", "content": " forgetting indexes "}, memory
    )
    assert "weak_point" in text
    assert "forgetting indexes" in memory.weak_points
    text, _ = await prep_tools.execute_prep_tool(
        "take_note", {"kind": "note", "content": "target: backend"}, memory
    )
    assert "target: backend" in memory.notes


async def test_web_search_empty_query_skips_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_search(args: dict, **kwargs) -> str:
        assert args["query"] == ""
        return json.dumps({"results": [], "text": "nothing"})

    monkeypatch.setattr(web_search_tool, "execute_web_search", fake_search)
    memory = _memory()
    text, hits = await prep_tools.execute_prep_tool("web_search", {"query": ""}, memory)
    assert (text, hits) == ("nothing", [])
    assert memory.notes == []


async def test_web_search_does_not_pollute_working_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Search queries stay out of working memory (tool steps already show them);
    the bounded note slots are reserved for real facts."""

    async def fake_search(args: dict, **kwargs) -> str:
        return json.dumps({"results": [{"title": "t"}], "text": "body"})

    monkeypatch.setattr(web_search_tool, "execute_web_search", fake_search)
    memory = _memory()
    text, hits = await prep_tools.execute_prep_tool(
        "web_search", {"query": "raft consensus"}, memory
    )
    assert text == "body"
    assert hits == [{"title": "t"}]
    assert memory.notes == []


async def test_web_search_non_json_passthrough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_search(args: dict, **kwargs) -> str:
        return "RAW-UPSTREAM"

    monkeypatch.setattr(web_search_tool, "execute_web_search", fake_search)
    text, hits = await prep_tools.execute_prep_tool("web_search", {"query": "x"}, _memory())
    assert (text, hits) == ("RAW-UPSTREAM", [])


async def test_web_search_non_list_results(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_search(args: dict, **kwargs) -> str:
        return json.dumps({"results": "nope", "text": "T"})

    monkeypatch.setattr(web_search_tool, "execute_web_search", fake_search)
    text, hits = await prep_tools.execute_prep_tool("web_search", {"query": "x"}, _memory())
    assert (text, hits) == ("T", [])


async def test_company_info_returns_catalog_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(company_info_tool, "get_company_context", lambda company: f"CTX:{company}")
    text, hits = await prep_tools.execute_prep_tool(
        "company_info", {"company": "bytedance"}, _memory()
    )
    assert (text, hits) == ("CTX:bytedance", [])


# --- tool_exec failure paths ---


def _callback(run_named_tool, **kwargs):
    return build_execute_callback(
        run_named_tool=run_named_tool,
        memory=kwargs.get("memory", _memory()),
        db=kwargs.get("db"),
        search_groups=kwargs.get("search_groups", []),
        asked_user=kwargs.get("asked_user"),
        error_context=kwargs.get("error_context"),
    )


def _stub_registry_timeouts(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Point every registry timeout lookup at a stub spec with the given value."""
    from types import SimpleNamespace

    import realmock.domains.prep.agents.tool_exec as tool_exec

    monkeypatch.setattr(
        tool_exec,
        "TOOL_REGISTRY",
        {"web_search": SimpleNamespace(timeout_seconds=seconds)},
    )


async def test_execute_timeout_reports_tool_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timed-out call auto-retries twice, then reports a structured tool_timeout."""
    calls = 0

    async def slow(name, args, db):
        nonlocal calls
        calls += 1
        await asyncio.sleep(5)
        return "late", []

    import realmock.domains.prep.agents.tool_exec as tool_exec

    _stub_registry_timeouts(monkeypatch, 0.05)
    execute = _callback(slow)
    out = await execute("web_search", {"query": "slow q"})
    # The transient timeout got the full automatic-retry treatment first.
    assert calls == 1 + tool_exec._TOOL_RETRY_ATTEMPTS
    assert "tool_timeout" in out
    assert "exceeded its" in out


async def test_execute_search_failure_appends_constraint_and_allows_retry() -> None:
    """Retrieval outages auto-retry; failed calls stay uncached for real retries."""
    calls = 0

    async def flaky(name, args, db):
        nonlocal calls
        calls += 1
        return "SEARCH_UNAVAILABLE\nbackend down", []

    execute = _callback(flaky)
    first = await execute("web_search", {"query": "q"})
    assert "[System constraint] Retrieval failed." in first
    second = await execute("web_search", {"query": "q"})
    assert "Duplicate call skipped" not in second
    # Each execute burns 1 + automatic retries; two executes = 6 runs.
    assert calls == 2 * (1 + 2)


async def test_execute_circuit_opens_after_three_consecutive_failures() -> None:
    """The streak counts execute() outcomes; retries collapse into one tally."""
    calls = 0

    async def always_down(name, args, db):
        nonlocal calls
        calls += 1
        return "SEARCH_UNAVAILABLE\nbackend down", []

    execute = _callback(always_down)
    for i in range(3):
        out = await execute("web_search", {"query": f"q{i}"})
        assert "circuit_open" not in out
        assert f'"breaker": "{i + 1}/3"' in out, "failures must expose the tally"
    assert calls == 3 * (1 + 2)
    # Fourth call is refused without spending another tool call.
    blocked = await execute("web_search", {"query": "q3"})
    assert "circuit_open" in blocked
    assert calls == 3 * (1 + 2)


async def test_execute_success_resets_error_streak() -> None:
    """A recovered call (auto-retry success) clears the breaker streak."""
    calls = 0

    async def flaky_then_ok(name, args, db):
        nonlocal calls
        calls += 1
        if calls == 1:
            return "SEARCH_UNAVAILABLE\nbackend down", []
        return "ok result", []

    execute = _callback(flaky_then_ok)
    # First execute: attempt 1 fails, attempt 2 (auto-retry) succeeds.
    assert "ok result" in await execute("web_search", {"query": "q0"})
    assert "ok result" in await execute("web_search", {"query": "q1"})
    # Streak was reset by the recovery: three more full failures needed to trip.
    await execute("web_search", {"query": "q2"})
    await execute("web_search", {"query": "q3"})
    out = await execute("web_search", {"query": "q4"})
    assert "circuit_open" not in out


async def test_execute_unexpected_exception_returns_json_and_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: list[dict] = []

    async def boom(name, args, db):
        raise RuntimeError("disk exploded")

    import realmock.domains.prep.agents.tool_exec as tool_exec

    monkeypatch.setattr(
        tool_exec,
        "log_agent_error",
        lambda **kw: records.append(kw),
    )
    execute = _callback(boom, error_context={"domain": "prep", "session": "7"})
    out = await execute("company_info", {"company": "x"})
    payload = json.loads(out.split("\n", 1)[1])
    assert payload["error"] == "tool_failed"
    assert payload["tool"] == "company_info"
    assert records and records[0]["domain"] == "prep"
    assert records[0]["session"] == "7"
    assert records[0]["kind"] == "tool_failed"


async def test_execute_does_not_retry_deterministic_error() -> None:
    """A deterministic failure (bad input) is terminal: one call, no retries."""
    calls = 0

    async def invalid(name, args, db):
        nonlocal calls
        calls += 1
        raise ValueError("bad argument for request")

    execute = _callback(invalid)
    out = await execute("web_search", {"query": "q"})
    assert calls == 1
    assert "tool_failed" in out


async def test_execute_marker_inside_successful_content_is_not_an_outage() -> None:
    """A successful result that merely quotes a retrieval marker is kept."""
    calls = 0

    async def ok(name, args, db):
        nonlocal calls
        calls += 1
        return "Article: search temporarily unavailable is discussed here.", []

    execute = _callback(ok)
    out = await execute("web_search", {"query": "q"})
    assert calls == 1
    assert "retrieval_failed" not in out
    assert "Article:" in out


async def test_execute_non_retrieval_tool_never_classified_as_retrieval_failure() -> None:
    """A write tool's summary quoting the marker must not be discarded."""
    calls = 0

    async def ok(name, args, db):
        nonlocal calls
        calls += 1
        return "SEARCH_UNAVAILABLE mentioned in summary", []

    execute = _callback(ok)
    out = await execute("memory_write", {"summary": "Keyed fact"})
    assert calls == 1
    assert "retrieval_failed" not in out
    assert "SEARCH_UNAVAILABLE mentioned" in out


async def test_execute_timeout_is_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: list[dict] = []

    async def slow(name, args, db):
        await asyncio.sleep(5)
        return "late", []

    import realmock.domains.prep.agents.tool_exec as tool_exec

    _stub_registry_timeouts(monkeypatch, 0.05)
    monkeypatch.setattr(
        tool_exec,
        "log_agent_error",
        lambda **kw: records.append(kw),
    )
    execute = _callback(slow, error_context={"domain": "prep", "session": "9"})
    out = await execute("web_search", {"query": "slow q"})
    assert "tool_timeout" in out
    assert records and records[0]["kind"] == "timeout"
    assert records[0]["tool"] == "web_search"


def test_tool_round_policy_constants() -> None:
    import realmock.domains.prep.agents.agent as prep_agent
    import realmock.domains.prep.agents.tool_exec as tool_exec

    # Per-turn budget 12 rounds x 6 tools; breaker trips on 3 straight failures.
    assert prep_agent._MAX_TOOL_ROUNDS == 12
    assert prep_agent._MAX_TOOLS_PER_ROUND == 6
    assert tool_exec._TOOL_CIRCUIT_BREAKER_STREAK == 3


# --- ask_user dialog shapes ---


def test_ask_event_defaults_to_single_options_with_custom() -> None:
    from realmock.domains.prep.agents.ask_user import _build_ask_event

    event = _build_ask_event("Next?", ["a", "b"])
    assert event == {
        "question": "Next?",
        "options": ["a", "b"],
        "selection": "single",
        "widget": "options",
        "scale": {},
        "allow_custom": True,
        "suggested": "a",
    }


def test_ask_options_capped_at_eight() -> None:
    from realmock.domains.prep.agents.ask_user import normalize_ask_options

    assert len(normalize_ask_options([f"o{i}" for i in range(10)])) == 8
    assert normalize_ask_options(["a", "b", "a", " a "]) == ["a", "b"]


def test_ask_options_non_list_degrades_to_free_text() -> None:
    """A non-array ``options`` must not raise and must not become one option per character."""
    from realmock.domains.prep.agents.ask_user import normalize_ask_options, normalize_ask_questions

    assert normalize_ask_options(5) == []
    assert normalize_ask_options("Yes, No") == []
    assert normalize_ask_options({"description": "d"}) == []
    # The question still renders: no options means a free-text dialog.
    events = normalize_ask_questions({"question": "Pick one", "options": 5})
    assert events is not None
    assert events[0]["options"] == []
    assert events[0]["allow_custom"] is True
    assert events[0]["suggested"] is None


def test_ask_suggested_index_non_finite_degrades_to_first_option() -> None:
    """A non-finite suggested index must fall back, not raise out of the turn."""
    from realmock.domains.prep.agents.ask_user import normalize_ask_questions

    events = normalize_ask_questions(
        {"question": "Pick one", "options": ["a", "b"], "suggested_index": float("inf")}
    )
    assert events is not None
    assert events[0]["suggested"] == "a"


def test_ask_slider_scale_validation() -> None:
    from realmock.domains.prep.agents.ask_user import normalize_ask_scale

    assert normalize_ask_scale("slider", {"min": 0, "max": 10, "unit": "h"}) == {
        "min": 0.0,
        "max": 10.0,
        "step": 1.0,
        "unit": "h",
    }
    assert normalize_ask_scale("slider", {"min": 5, "max": 5}) is None
    assert normalize_ask_scale("slider", None) is None
    assert normalize_ask_scale("slider", {"min": True, "max": 10}) is None
    assert normalize_ask_scale("slider", {"min": 0, "max": float("inf")}) is None
    assert normalize_ask_scale("rating", {}) == {"max": 5}
    assert normalize_ask_scale("rating", {"max": 99}) == {"max": 10}
    assert normalize_ask_scale("rating", {"max": 1}) == {"max": 3}


def test_ask_allow_custom_only_explicit_negatives_off() -> None:
    from realmock.domains.prep.agents.ask_user import normalize_ask_allow_custom

    assert normalize_ask_allow_custom(True) is True
    assert normalize_ask_allow_custom(None) is True
    assert normalize_ask_allow_custom(False) is False
    assert normalize_ask_allow_custom(0) is False
    assert normalize_ask_allow_custom("false") is False
    assert normalize_ask_allow_custom("No") is False


def test_ask_invalid_scale_degrades_to_options() -> None:
    from realmock.domains.prep.agents.ask_user import _build_ask_event

    event = _build_ask_event("Q?", ["a", "b"], widget="slider", scale={"min": 1})
    assert event is not None and event["widget"] == "options"
    assert _build_ask_event("Q?", ["only"], widget="slider", scale=None) is None


def test_ask_options_less_question_becomes_free_text() -> None:
    """A question about user-specific facts needs no guessed options: without
    options the dialog renders as free-text only (and never a stray badge)."""
    from realmock.domains.prep.agents.ask_user import _build_ask_event

    event = _build_ask_event("你有几年后端经验?", [], widget="options")
    assert event is not None
    assert event["options"] == []
    assert event["allow_custom"] is True
    assert event["suggested"] is None
    # allow_custom explicitly off would leave no answer channel: forced back on.
    forced = _build_ask_event("Q?", [], widget="options", allow_custom=False)
    assert forced is not None and forced["allow_custom"] is True
    # A suggested index without options resolves to no recommendation.
    assert _build_ask_event("Q?", [], widget="options", suggested_index=0)["suggested"] is None


async def test_ask_dispatch_hands_full_payload_to_the_gate() -> None:
    """The tool hands the whole dialog to the gate and emits nothing itself.

    The channel that persists the pause state sends the dialog, so the payload
    must survive intact on the gate dict for the streaming and sync channels
    alike.
    """
    from realmock.platform.capabilities.ai.agent.loop import AgentPause

    asked_user: dict[str, bool] = {"on": False}
    execute = _callback(
        lambda name, args, db: (_ for _ in ()).throw(AssertionError("must not run")),
        asked_user=asked_user,
    )
    with pytest.raises(AgentPause):
        await execute(
            "ask_user",
            {
                "question": "Which areas?",
                "options": ["a", "b", "c"],
                "selection": "multi",
                "widget": "options",
                "allow_custom": False,
            },
        )
    assert asked_user["on"] is True
    event = asked_user["event"]
    assert event["question"] == "Which areas?"
    assert event["selection"] == "multi"
    assert event["allow_custom"] is False


async def test_ask_dispatch_slider_without_options() -> None:
    from realmock.platform.capabilities.ai.agent.loop import AgentPause

    asked_user: dict[str, bool] = {"on": False}
    execute = _callback(
        lambda name, args, db: (_ for _ in ()).throw(AssertionError("must not run")),
        asked_user=asked_user,
    )
    with pytest.raises(AgentPause):
        await execute(
            "ask_user",
            {
                "question": "Hours per week?",
                "options": [],
                "widget": "slider",
                "scale": {"min": 0, "max": 20, "unit": "h"},
            },
        )
    event = asked_user["event"]
    assert event["widget"] == "slider"
    assert event["scale"]["max"] == 20


async def test_ask_dispatch_incomplete_returns_observation() -> None:
    execute = _callback(lambda name, args, db: ("", []))
    out = await execute("ask_user", {"question": "", "options": []})
    assert "incomplete" in out


def test_ask_suggested_resolution() -> None:
    from realmock.domains.prep.agents.ask_user import _build_ask_event, fallback_reply

    assert fallback_reply("zh-CN") != fallback_reply("en")
    assert fallback_reply(None) == fallback_reply("en")
    event = _build_ask_event("Q?", ["a", "b", "c"], suggested_index=2)
    assert event is not None and event["suggested"] == "c"
    # Out-of-range indices clamp to the nearest bound; non-numeric falls back to first.
    assert _build_ask_event("Q?", ["a", "b"], suggested_index=9)["suggested"] == "b"
    assert _build_ask_event("Q?", ["a", "b"], suggested_index=-4)["suggested"] == "a"
    assert _build_ask_event("Q?", ["a", "b"], suggested_index="x")["suggested"] == "a"
    slider = _build_ask_event("Q?", [], widget="slider", scale={"min": 0, "max": 10, "unit": "h"})
    assert slider is not None and slider["suggested"] == "0.0h"
    rating = _build_ask_event("Q?", [], widget="rating", scale={})
    assert rating is not None and rating["suggested"] is None


def test_reply_locale_helpers() -> None:
    from realmock.domains.prep.agents.context import infer_text_locale, normalize_ui_locale

    assert normalize_ui_locale("zh-CN") == "zh-CN"
    assert normalize_ui_locale("fr") == ""
    assert normalize_ui_locale(None) == ""
    assert infer_text_locale("本科毕业于济南大学，无实习经历怎么办") == "zh-CN"
    assert infer_text_locale("How do I prepare for a backend interview at ByteDance") == "en"
    assert infer_text_locale("") == "zh-CN"


async def test_tool_step_carries_args_and_result() -> None:
    from realmock.domains.prep.agents.streaming import event_loopbacks

    seen: list[dict] = []
    events: asyncio.Queue = asyncio.Queue()
    _, on_tool, _ = event_loopbacks(events, on_tool_step=seen.append)
    await on_tool("web_search", {"query": "q", "max_results": 3}, "obs text", "c1")
    assert seen[0]["args"] == {"max_results": "3", "query": "q"}
    assert seen[0]["result"] == "obs text"
    assert seen[0]["query"] == "q"
    event = await events.get()
    assert event["type"] == "tool_step" and event["result"] == "obs text"


# --- memory tools (sessions.db roundtrip) ---


async def test_memory_write_list_detail_roundtrip(db) -> None:
    from realmock.domains.prep.services import list_memories

    assert list_memories(db, limit=1) is not None
    text, hits = await prep_tools.execute_prep_tool(
        "memory_write",
        {
            "summary": "User targets backend roles",
            "tags": ["target", "backend"],
            "user_input": "I want backend",
            "origin": "user_emphasis",
        },
        _memory(),
    )
    assert hits == []
    payload = json.loads(text)
    assert payload["id"] > 0

    text, _ = await prep_tools.execute_prep_tool("memory_list_summaries", {"limit": 5}, _memory())
    items = json.loads(text)["memories"]
    assert any(
        i["id"] == payload["id"] and i["summary"] == "User targets backend roles" for i in items
    )

    text, _ = await prep_tools.execute_prep_tool(
        "memory_get_detail", {"id": payload["id"]}, _memory()
    )
    detail = json.loads(text)
    assert detail["user_input"] == "I want backend"
    assert set(detail["tags"]) == {"target", "backend"}

    text, _ = await prep_tools.execute_prep_tool("memory_list_tags", {}, _memory())
    assert "backend" in json.loads(text)["tags"]


async def test_memory_write_requires_summary_and_validates_id(db) -> None:
    text, _ = await prep_tools.execute_prep_tool("memory_write", {"tags": ["x"]}, _memory())
    assert "missing summary" in text
    text, _ = await prep_tools.execute_prep_tool("memory_get_detail", {"id": -3}, _memory())
    assert json.loads(text)["error"] == "invalid_id"
    text, _ = await prep_tools.execute_prep_tool("memory_get_detail", {"id": 999999999}, _memory())
    assert json.loads(text)["error"] == "not_found"


async def test_memory_get_detail_non_finite_id_degrades() -> None:
    """A non-finite memory id degrades to the invalid-id answer, not raise.

    ``json.loads`` accepts ``Infinity`` (and ``1e400``), so a model answer can
    carry ``inf``; ``int(float('inf'))`` raises OverflowError, which is not a
    ValueError and therefore slips past the tolerant coercion.
    """
    from realmock.domains.prep.agents.tools.memory.get_detail import run_memory_get_detail

    cases = [{"id": float("inf")}, json.loads('{"id": Infinity}')]
    for args in cases:
        text, hits = await run_memory_get_detail(args, _memory())
        assert json.loads(text) == {"error": "invalid_id"}
        assert hits == []


async def test_memory_list_summaries_non_finite_limit_degrades(monkeypatch) -> None:
    """A non-finite limit falls back to the default page size, not raise.

    ``json.loads`` accepts ``Infinity`` (and ``1e400``), so a model answer can
    carry ``inf``; ``int(float('inf'))`` raises OverflowError, which is not a
    ValueError and therefore slips past the tolerant coercion.
    """
    from realmock.domains.prep.agents.tools.memory import list_summaries as list_summaries_mod
    from realmock.domains.prep.services import MEMORY_LIST_DEFAULT_LIMIT

    seen: list[int] = []

    def _fake_list_summaries_sync(tag, limit):
        seen.append(limit)
        return '{"memories": []}'

    monkeypatch.setattr(list_summaries_mod, "_list_summaries_sync", _fake_list_summaries_sync)
    cases = [{"limit": float("inf")}, json.loads('{"limit": Infinity}')]
    for args in cases:
        text, hits = await list_summaries_mod.run_memory_list_summaries(args, _memory())
        assert json.loads(text) == {"memories": []}
        assert hits == []
    assert seen == [MEMORY_LIST_DEFAULT_LIMIT, MEMORY_LIST_DEFAULT_LIMIT]


# --- Agent state recovery ---


def test_load_messages_corrupt_json_recovers_empty() -> None:
    agent = _agent(messages="not-json{{{")
    assert agent.messages == []


def test_load_messages_non_object_row_recovers_empty() -> None:
    """A JSON list holding a non-object row is unreadable history, not a crash.

    Every turn path builds ``PrepAgent``, and working-memory loading indexes
    rows as dicts: one bad row used to raise AttributeError out of the
    constructor (a 500 on chat/compact with no way to recover). Non-object
    rows degrade like the other corrupt payloads: raw history is kept for the
    backup and the turn starts from an empty history.
    """
    raw = '[{"role": "user", "content": "hi"}, 42]'
    agent = _agent(messages=raw)
    assert agent.messages == []
    assert agent._history_corrupt_raw == raw, "the raw payload stays available for the backup"


def test_corrupt_history_backed_up_before_overwrite(db) -> None:
    """The unreadable payload is archived before a save overwrites it."""
    from realmock.platform.core.constants import SessionStatus

    raw = "not-json{{{"
    session = PrepSession(access_token="tok", status="active", messages=raw)
    db.add(session)
    db.commit()
    db.refresh(session)
    agent = PrepAgent(session, SimpleNamespace(context_window=8000))
    assert agent.messages == []
    agent.messages.append({"role": "user", "content": "q"})
    agent._save(db)
    archived = (
        db.query(PrepSession).filter(PrepSession.status == SessionStatus.ARCHIVED.value).all()
    )
    assert any(b.messages == raw for b in archived)
    # The flag clears: a second save must not duplicate the backup.
    agent._save(db)
    archived = (
        db.query(PrepSession).filter(PrepSession.status == SessionStatus.ARCHIVED.value).all()
    )
    assert sum(1 for b in archived if b.messages == raw) == 1


async def test_ensure_system_seeds_coach_prompt() -> None:
    agent = _agent()
    assert agent.messages == []
    await agent._ensure_system(db=None)
    # Prefix-stable seed: one system message per block, stable instructions first.
    assert agent.messages and all(m["role"] == "system" for m in agent.messages)
    assert "interview-prep coach" in agent.messages[0]["content"]
    # Second call is a no-op once the history exists.
    seeded = list(agent.messages)
    await agent._ensure_system(db=None)
    assert agent.messages == seeded


# --- HTTP: create + history scrub ---


def test_create_prep_session_issues_id_and_cookie(db) -> None:
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/prep/sessions",
            json={"target_role": "Backend", "target_company": "bytedance"},
        )
    assert resp.status_code == 200
    assert isinstance(resp.json()["id"], int)
    assert resp.headers.get("set-cookie"), "creation must issue a session cookie"


def test_get_prep_messages_sanitizes_without_mutating_db(db) -> None:
    token = new_access_token()
    raw = json.dumps(
        [
            {"role": "system", "content": "sys"},
            {"role": "assistant", "content": "hello <|im_start|>leak"},
        ],
        ensure_ascii=False,
    )
    session = PrepSession(access_token=token, status="active", messages=raw)
    db.add(session)
    db.commit()
    db.refresh(session)

    with TestClient(app) as client:
        resp = client.get(
            f"/api/v1/prep/sessions/{session.id}/messages",
            headers={"X-Interview-Token": token},
        )
    assert resp.status_code == 200
    assistant = [m for m in resp.json() if m["role"] == "assistant"]
    assert len(assistant) == 1
    assert "<|im_start|>" not in assistant[0]["content"]
    assert "hello" in assistant[0]["content"]
    # Stored history keeps the original bytes; scrubbing is display-only.
    db.refresh(session)
    assert "<|im_start|>" in session.messages


# --- Error contract: business errors propagate, nothing else does ---


async def test_execute_business_error_propagates() -> None:
    from realmock.platform.core.errors import CATALOG, ApiBusinessError

    async def forbidden(name, args, db):
        raise ApiBusinessError(CATALOG["A3001"], message="gone")

    execute = _callback(forbidden, error_context={"domain": "prep", "session": "1"})
    try:
        await execute("memory_list_tags", {})
    except ApiBusinessError as exc:
        assert exc.error_code == "A3001"
    else:
        raise AssertionError("ApiBusinessError must propagate, not become an observation")


async def test_execute_refuses_tools_after_dialog() -> None:
    calls = 0

    async def runner(name, args, db):
        nonlocal calls
        calls += 1
        return "obs", []

    # Dialog already shown: domain tools are refused without executing.
    execute = _callback(runner, asked_user={"on": True})
    out = await execute("web_search", {"query": "q"})
    assert "already awaiting the user" in out
    # A second dialog in the same turn is refused as well.
    dup = await execute("ask_user", {"question": "Q?", "options": ["a", "b"]})
    assert "already shown this turn" in dup
    assert calls == 0


async def test_timeout_observation_carries_structured_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def slow(name, args, db):
        await asyncio.sleep(5)
        return "late", []

    _stub_registry_timeouts(monkeypatch, 0.05)
    execute = _callback(slow)
    out = await execute("web_search", {"query": "slow q"})
    line = next(text for text in out.splitlines() if text.startswith("{"))
    payload = json.loads(line)
    assert payload["error"] == "tool_timeout"
    assert payload["consecutive_failures"] == 1
    assert payload["breaker"] == "1/3"


def test_definitions_cover_registry() -> None:
    """Model-facing definitions must stay a superset of the dispatch registry."""
    defs = {d["function"]["name"] for d in prep_tools.PREP_TOOL_DEFINITIONS}
    assert set(prep_tools.TOOL_REGISTRY) <= defs


# --- memory_write idempotency ---


async def test_memory_write_deduplicates_by_summary(db) -> None:
    from realmock.domains.prep.services import list_memories

    memory = _memory()
    first, _ = await prep_tools.execute_prep_tool(
        "memory_write", {"summary": "Idempotent target fact", "tags": ["t"]}, memory
    )
    second, _ = await prep_tools.execute_prep_tool(
        "memory_write", {"summary": "Idempotent target fact", "tags": ["t"]}, _memory()
    )
    assert json.loads(first)["id"] == json.loads(second)["id"]
    assert json.loads(second).get("deduplicated") is True
    db.expire_all()
    rows = [r for r in list_memories(db, limit=50) if r.summary == "Idempotent target fact"]
    assert len(rows) == 1


async def test_memory_write_idempotency_key_survives_retries(db) -> None:
    memory = _memory()
    args = {"summary": "Keyed fact for retry", "idempotency_key": "turn-42-topic"}
    first, _ = await prep_tools.execute_prep_tool("memory_write", args, memory)
    second, _ = await prep_tools.execute_prep_tool("memory_write", args, memory)
    assert json.loads(first)["id"] == json.loads(second)["id"]
    assert json.loads(second).get("deduplicated") is True


async def test_memory_write_per_turn_budget(db) -> None:
    """At most 2 memory_write dispatches per turn; the 3rd is refused without side effects."""
    agent = _agent()
    kw = {"db": db}
    # An invalid call (missing summary) is refused without burning budget.
    wasted, _ = await agent._run_named_tool("memory_write", {"tags": ["x"]}, **kw)
    assert "[memory_write] Missing summary" in wasted
    assert agent._turn_state.memory_writes == 0
    first, _ = await agent._run_named_tool("memory_write", {"summary": "Budget fact one"}, **kw)
    second, _ = await agent._run_named_tool("memory_write", {"summary": "Budget fact two"}, **kw)
    assert "Budget exhausted" not in first + second
    third, _ = await agent._run_named_tool("memory_write", {"summary": "Budget fact three"}, **kw)
    assert "Budget exhausted" in third
    agent._turn_state.reset()
    fourth, _ = await agent._run_named_tool("memory_write", {"summary": "Budget fact four"}, **kw)
    assert "Budget exhausted" not in fourth


# --- Context cache layout ---


def test_system_messages_are_prefix_stable() -> None:
    from realmock.domains.prep.agents.context import (
        LANG_HINT_MARKER,
        PREP_SYSTEM,
        build_system_message,
        build_system_messages,
    )

    blocks = build_system_messages(
        db=None, resume_id=None, target_company="", linked_session_id=None
    )
    assert len(blocks) >= 1
    assert all(b["role"] == "system" for b in blocks)
    # Stable instructions first and byte-identical regardless of volatile tail.
    assert blocks[0]["content"] == PREP_SYSTEM
    # Reply-language hint is a per-turn suffix, never part of the seed.
    assert all(LANG_HINT_MARKER not in b["content"] for b in blocks)
    assert LANG_HINT_MARKER not in build_system_message(db=None, resume_id=None, target_company="")


def test_upsert_lang_hint_is_idempotent() -> None:
    from realmock.domains.prep.agents.context import LANG_HINT_MARKER, upsert_lang_hint

    base = [{"role": "user", "content": "hi"}]
    once = upsert_lang_hint(base, "zh-CN")
    assert once[-1]["role"] == "system"
    assert once[-1]["content"].startswith(LANG_HINT_MARKER)
    twice = upsert_lang_hint(once, "en")
    hints = [m for m in twice if str(m.get("content") or "").startswith(LANG_HINT_MARKER)]
    # No accumulation: exactly one trailing hint, refreshed to the new locale.
    assert len(hints) == 1 and twice[-1] is hints[0]
    assert "UI language is en." in hints[0]["content"]


# --- Schema validation ---


def test_message_request_rejects_blank_content() -> None:
    import pydantic

    from realmock.domains.prep.schemas import PrepMessageRequest

    with pytest.raises(pydantic.ValidationError):
        PrepMessageRequest(content="   ")
    assert PrepMessageRequest(content="  hi ").content == "hi"


def test_memory_batch_delete_rejects_empty_ids() -> None:
    import pydantic

    from realmock.domains.prep.schemas import PrepMemoryBatchDelete

    with pytest.raises(pydantic.ValidationError):
        PrepMemoryBatchDelete(ids=[])


# --- Context breakdown ---


def test_context_breakdown_buckets_messages() -> None:
    from realmock.domains.prep.agents.context import (
        BREAKDOWN_ORDER,
        build_context_breakdown,
    )

    counts = build_context_breakdown(
        [
            {"role": "system", "content": "Coach instructions"},
            {"role": "user", "content": "hello world"},
            {
                "role": "assistant",
                "content": "hi there",
                "thinking": "reasoning here",
                "tool_calls": [{"id": "c1", "function": {"name": "quiz"}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "observation text"},
            {"role": "system", "content": "[Working memory]\n{}"},
            {"role": "system", "content": "[Conversation Minutes] prior notes"},
            {"role": "system", "content": "[Referenced sessions]\nLinked session #1"},
            {"role": "system", "content": "[Reply language] The UI language is en."},
        ]
    )
    assert set(counts) == set(BREAKDOWN_ORDER)
    assert counts["user"] > 0 and counts["assistant"] > 0
    assert counts["thinking"] > 0 and counts["tools"] > 0
    # Seeded prompt and lang hint are system; memory/summary/refs are memory.
    assert counts["system"] > 0 and counts["memory"] > 0
    assert counts["other"] == 0


def test_strip_ref_blocks_keeps_history_clean() -> None:
    from realmock.domains.prep.agents.context import strip_ref_blocks

    kept = [{"role": "user", "content": "q"}]
    messages = kept + [{"role": "system", "content": "[Referenced sessions]\nLinked session #2"}]
    assert strip_ref_blocks(messages) == kept


def test_format_linked_sessions_caps_and_skips_unknown(db) -> None:
    import json as _json

    from realmock.domains.prep.agents.context import format_linked_sessions
    from realmock.domains.prep.models import PrepSession
    from realmock.platform.core.session_auth import new_access_token as _token

    first = PrepSession(
        access_token=_token(),
        status="active",
        messages=_json.dumps([{"role": "user", "content": "turn one"}]),
    )
    second = PrepSession(
        access_token=_token(),
        status="active",
        messages=_json.dumps([{"role": "user", "content": "turn two"}]),
    )
    db.add_all([first, second])
    db.commit()
    db.refresh(first)
    db.refresh(second)
    out = format_linked_sessions(
        db,
        [first.id, 999999999, second.id, first.id, -3],
        exclude_id=second.id + 1000,
    )
    assert "turn one" in out and "turn two" in out
    # Self references never leak into the block.
    own = format_linked_sessions(db, [first.id], exclude_id=first.id)
    assert own == ""


def test_message_request_context_refs_bounded() -> None:
    import pydantic

    from realmock.domains.prep.schemas import PrepMessageRequest

    assert PrepMessageRequest(content="hi", context_session_ids=[1, 2]).context_session_ids == [
        1,
        2,
    ]
    assert PrepMessageRequest(content="hi").context_session_ids is None
    with pytest.raises(pydantic.ValidationError):
        PrepMessageRequest(content="hi", context_session_ids=[1, 2, 3, 4, 5, 6])


def test_resolve_timeout_clamps_override_and_falls_back() -> None:
    """Model-supplied timeout_seconds clamps to 5-180; otherwise the spec
    default (or the control-tool/fallback values) applies."""
    from realmock.domains.prep.agents.tool_exec import (
        _TOOL_TIMEOUT_SEC,
        _resolve_timeout,
    )

    # Overrides clamp into the 5-180 window from both sides.
    assert _resolve_timeout("web_search", {"timeout_seconds": 10_000}) == 180.0
    assert _resolve_timeout("web_search", {"timeout_seconds": 0.5}) == 5.0
    # Non-positive / non-numeric overrides are ignored, not clamped.
    spec_default = _resolve_timeout("web_search", {})
    assert _resolve_timeout("web_search", {"timeout_seconds": -3}) == spec_default
    assert _resolve_timeout("web_search", {"timeout_seconds": "soon"}) == spec_default
    assert spec_default == 25.0  # registry-declared web_search default
    # Registry-less control tools and unknown names use their fallbacks.
    # ask_user never reaches timeout resolution (early dispatch), so it falls
    # back like any unknown name.
    assert _resolve_timeout("ask_user", {}) == _TOOL_TIMEOUT_SEC
    assert _resolve_timeout("compact_context", {}) == 150.0
    assert _resolve_timeout("no_such_tool", {}) == _TOOL_TIMEOUT_SEC


async def test_execute_failure_masks_embedded_credential(caplog) -> None:
    """An upstream error quoting the rejected key must not leak it to the model.

    Provider failures arrive as a sentence ("Incorrect API key provided:
    sk-..."), so the detail is scanned token by token: the whole-value
    heuristic never fires on a multi-word message. The log line carries the
    same sanitized detail. The traceback remains attached for diagnosis, and
    the log formatter redacts its rendered exception text before operator
    output.
    """
    import logging

    async def boom(name, args, db):
        raise RuntimeError("provider 401: Incorrect API key provided: sk-proj-abcdefghij123456789")

    execute = _callback(boom)
    with caplog.at_level(logging.WARNING, logger="realmock.domains.prep.agents.tool_exec"):
        out = await execute("company_info", {"company": "x"})
    assert "tool_failed" in out
    assert "sk-proj-abcdefghij123456789" not in out
    assert "sk-proj-abcdefghij123456789" not in caplog.text
    # The failure must actually be logged, with the sanitized detail: an
    # empty log would also contain no credential.
    warnings = [
        r
        for r in caplog.records
        if r.name == "realmock.domains.prep.agents.tool_exec" and "Tool failed" in r.getMessage()
    ]
    assert warnings, "the tool failure must be logged"
    # The traceback stays attached for diagnosis; the configured pipeline
    # (RedactFilter + SafeFormatter) is what scrubs the rendered text.
    from realmock.platform.core.logging import SafeFormatter

    formatter = SafeFormatter()
    for record in warnings:
        rendered = formatter.format(record)
        assert "sk-proj-abcdefghij123456789" not in rendered
        assert "Incorrect API key provided" in rendered


async def test_retrieval_failure_masks_returned_error_text(monkeypatch) -> None:
    """A returned SEARCH_UNAVAILABLE body is upstream error text and is redacted.

    The search backend reports its outage as the returned observation (not an
    exception), so the text flows into the model observation and the persisted
    error record without ever passing through an except block that redacts.
    """
    import realmock.domains.prep.agents.tool_exec as tool_exec

    records: list[dict] = []
    monkeypatch.setattr(tool_exec, "log_agent_error", lambda **kw: records.append(kw))
    monkeypatch.setattr(tool_exec, "_RETRY_PAUSE_SECONDS", 0)

    async def failing(name, args, db):
        return "SEARCH_UNAVAILABLE\n401 Unauthorized: sk-proj-abcdefghij123456789", []

    execute = _callback(failing)
    out = await execute("web_search", {"query": "q"})
    assert "sk-proj-abcdefghij123456789" not in out
    assert records, "the retrieval failure must be persisted"
    assert all("sk-proj-abcdefghij123456789" not in str(r.get("message")) for r in records)
