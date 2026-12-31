"""Unified Agent loop: one step = one LLM call + this round's tool execution.

Aligned with the step in Pi ``agentLoop`` / DeepSeek Harness (model request + tools it calls).
Domain tools register with an OpenAI tools schema + ``execute`` callback (a minimal form of the Harness principle "capabilities are plugins"),
without introducing Cordis, MCP, shell, or sub-Agents.

Layered by responsibility:
- ``loop.py``: main ``run_agent_loop`` orchestration and result structures;
- ``llm_round.py``: one LLM round (streaming preferred) and tool-result truncation;
- ``hints.py``: closing/correction/countdown hints;
- ``halt.py``: the ``AgentHalt`` terminate and ``AgentPause`` pause signals.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from realmock.platform.capabilities.ai.llm.tool_args import (
    decode_tool_arguments,
    parse_tool_arguments,
)
from realmock.platform.core.agent_error_log import error_scope, log_agent_error
from realmock.platform.core.errors import ApiBusinessError
from realmock.platform.core.security import redact_secrets_in_text

from .halt import AgentHalt, AgentPause
from .hints import _DRIFT_HINT, _DRIFT_MAX_CHARS, _WRAP_UP_HINT, countdown_hint
from .llm_round import (
    ExecuteFn,
    OnTextFn,
    OnThinkFn,
    OnToolFn,
    _call_llm_round,
    _truncate_tool_result,
)

logger = logging.getLogger(__name__)


def _join_thinking(parts: list[str]) -> str:
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


def budget_hint(
    round_i: int,
    max_rounds: int,
    max_tools_per_round: int,
    tool_calls_so_far: int,
) -> dict[str, str]:
    """Transient per-round budget line (never persisted into working memory).

    The model plans better when it knows the shape of its own budget: which
    round it is on, how many remain, how wide each round is, and how many
    calls it has already spent. Numbers change every round, so — like the
    countdown nudge — this rides as a transient suffix instead of a tools
    description to keep the provider prefix cache stable.
    """
    remaining = max_rounds - round_i - 1
    return {
        "role": "system",
        "content": (
            f"[Budget] Round {round_i + 1} of {max_rounds} ({remaining} remaining). "
            f"Up to {max_tools_per_round} tool calls this round; "
            f"{tool_calls_so_far} tool call(s) spent so far this turn. "
            "Plan batches within these limits."
        ),
    }


def build_environment_hint(llm: Any) -> dict[str, str]:
    """Serving-model + wall-clock anchor line, one per request, never persisted.

    Interview prep is time-sensitive (this season's processes, "recent"
    experience posts); without an anchor the model guesses the year. The
    model name grounds "which model are you" for BYOK setups where the
    serving model is a per-provider runtime fact no prompt can hardcode.
    Public so call paths that bypass the loop (domain regeneration calls)
    can anchor their requests the same way.
    """
    import datetime as _dt

    now = _dt.datetime.now().astimezone()
    # tzname() can be empty for exotic zoneinfo zones; fall back explicitly
    # (an f-string format spec cannot express this fallback).
    tz_name = now.tzname() or "UTC"
    model = str(getattr(llm, "model", "") or "").strip() or "unknown"
    return {
        "role": "system",
        "content": (
            f"[Context] Model in use: {model}. Current local date and time: "
            f"{now:%Y-%m-%d} ({now:%A}) {now:%H:%M}, timezone {tz_name}."
        ),
    }


def declared_tool_names(tools: list[dict[str, Any]] | None) -> frozenset[str]:
    """Names the model is allowed to call this round.

    Only tools present in the request's ``tools`` array are executable: a
    provider or prompt injection cannot turn an undeclared name into a real
    capability. Accepts both the OpenAI wrapper shape and a bare function
    schema so tests and alternate callers stay supported.
    """
    names: set[str] = set()
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function")
        spec = function if isinstance(function, dict) else tool
        name = spec.get("name")
        if name:
            names.add(str(name))
    return frozenset(names)


# One-shot continuation instruction when a final answer was cut by the model's
# output limit. The partial answer is already in history as an assistant turn.
_CONTINUATION_HINT = {
    "role": "system",
    "content": (
        "Your previous answer was cut off by the output token limit. Continue "
        "the answer seamlessly from exactly where it stopped — do not repeat "
        "any earlier text, do not re-greet, and do not add preamble."
    ),
}

# Visible marker when the answer still hits the cap after one continuation.
_TRUNCATION_MARKER = (
    "\n\n[Note: this answer reached the model's maximum output limit and may be incomplete.]"
)


def _usage_totals(llm: Any) -> tuple[int, int, int] | None:
    """(prompt, completion, cached) snapshot of the client accumulator; None when absent."""
    usage = getattr(llm, "usage", None)
    if usage is None:
        return None
    return (
        int(getattr(usage, "prompt_tokens", 0) or 0),
        int(getattr(usage, "completion_tokens", 0) or 0),
        int(getattr(usage, "cached_tokens", 0) or 0),
    )


def _round_usage_delta(llm: Any, before: tuple[int, int, int] | None) -> dict[str, int] | None:
    """Provider-reported usage delta of the round that just completed."""
    after = _usage_totals(llm)
    if before is None or after is None:
        return None
    return {
        "prompt_tokens": max(0, after[0] - before[0]),
        "completion_tokens": max(0, after[1] - before[1]),
        "cached_tokens": max(0, after[2] - before[2]),
    }


@dataclass
class LoopResult:
    """The result of one or more tool cycles."""

    messages: list[dict[str, Any]]
    final_content: str | None
    tool_used: bool
    halted: bool = False
    # Reasoning from every round, joined for display only; empty when the
    # provider does not return any.
    thinking: str = ""
    extras: dict[str, Any] = field(default_factory=dict)
    # True when a tool raised AgentPause: the raised tool_call stays OPEN (no
    # tool result appended) and the caller resumes it with an out-of-band
    # result (e.g. the user's dialog answer). Kept last so positional
    # construction by external callers stays stable.
    paused: bool = False


def _land_tool_result(
    working: list[dict[str, Any]],
    tc: dict[str, Any],
    result: str,
    status: str,
    tc_id: str,
) -> None:
    """Pair one call's result with its declaration on the working copy.

    A paused call stays open: no result is appended; the caller resumes it
    with the out-of-band result paired by ``tc_id``. An id-less declaration
    is normalized in place in BOTH cases — a landed result records ``tc_id``
    as its ``tool_call_id``, so the declaration must carry the same id or
    downstream pairing scans (pause marking, repair) would treat the call as
    still open and mint a second, conflicting id.
    """
    if status != "pause":
        working.append(
            {
                "role": "tool",
                "tool_call_id": tc_id,
                "content": result,
            }
        )
    if not tc.get("id"):
        tc["id"] = tc_id


async def _notify_tool(
    on_tool: OnToolFn | None,
    name: str,
    args: dict[str, Any],
    result: str,
    tc_id: str,
) -> None:
    """Fire the tool-step display callback; awaits awaitable returns.

    Display callbacks are observers: their failure is logged and never allowed
    to abort the round mid-landing (which would leave the remaining parallel
    results unpaired in the working history).
    """
    if on_tool is None:
        return
    try:
        maybe = on_tool(name, args, result, tc_id)
        if maybe is not None and inspect.isawaitable(maybe):
            await maybe
    except Exception:
        logger.warning("Agent tool-step callback failed tool=%s", name, exc_info=True)


def _make_thinking_emitter(
    round_thinking: list[str],
    thinking_state: dict[str, bool],
    on_thinking: OnThinkFn | None,
) -> Callable[[str], Awaitable[None]]:
    """Build one round's reasoning-delta emitter.

    Defined outside the loop so the closure captures only this round's
    arguments: the first segment after a previous round carries the display
    separator, while ``round_thinking`` keeps the original persisted segments.
    """

    async def emit_thinking(text: str) -> None:
        if not text:
            return
        display = ("\n\n" + text) if (thinking_state["emitted"] and not round_thinking) else text
        thinking_state["emitted"] = True
        round_thinking.append(text)
        if on_thinking is not None:
            try:
                maybe = on_thinking(display)
                if maybe is not None and inspect.isawaitable(maybe):
                    await maybe
            except Exception:
                logger.warning("Agent thinking callback failed", exc_info=True)

    return emit_thinking


async def _run_tool_call(
    tc: dict[str, Any],
    *,
    execute: ExecuteFn,
    allowed_names: frozenset[str],
    compact_observation: Callable[[str], Awaitable[str]] | None,
    allow_pause: bool,
    error_context: dict[str, Any] | None,
) -> tuple[str, str]:
    """Run one declared call; returns ``(result, status)`` with status ``ok``/``halt``/``pause``."""
    fn = tc.get("function") or {}
    name = str(fn.get("name") or "")
    if name not in allowed_names:
        logger.info("Agent rejected undeclared tool call tool=%s", name)
        return (
            json.dumps(
                {
                    "error": "unknown_tool",
                    "name": name,
                    "message": (
                        "This tool is not declared for this round. Call only "
                        "the tools supplied in the request."
                    ),
                },
                ensure_ascii=False,
            ),
            "ok",
        )
    raw_arguments = fn.get("arguments")
    args, argument_error = decode_tool_arguments(raw_arguments)
    if argument_error is not None:
        logger.info("Agent tool call has invalid arguments tool=%s: %s", name, argument_error)
        return (
            json.dumps(
                {
                    "error": "invalid_tool_arguments",
                    "tool": name,
                    "message": argument_error,
                },
                ensure_ascii=False,
            ),
            "ok",
        )
    try:
        result = await execute(name, args)
        if compact_observation is not None:
            result = await compact_observation(str(result or ""))
        else:
            result = _truncate_tool_result(str(result or ""))
        return result, "ok"
    except AgentPause as pause:
        if not allow_pause:
            # The caller cannot resume an open call: land the pause text as a
            # plain observation so the history stays protocol-complete.
            return pause.observation, "ok"
        # Display-only card text; the model-facing result arrives out-of-band
        # when the caller resumes the open call.
        return pause.observation, "pause"
    except AgentHalt as halt:
        observation = halt.observation
        if compact_observation is not None:
            observation = await compact_observation(observation)
        else:
            observation = _truncate_tool_result(observation)
        return observation, "halt"
    except Exception as tool_exc:
        if isinstance(tool_exc, ApiBusinessError):
            raise
        logger.warning("Tool execution failed tool=%s: %s", name, tool_exc)
        # Domain guards that persist their own failure record mark the
        # exception with ``already_logged`` and classify it via ``error_kind``
        # (see ToolGuardError in the interview domain). The attributes are a
        # duck-typed contract: absent ones fall back to a plain tool failure,
        # exactly one record per failure.
        if not getattr(tool_exc, "already_logged", False):
            domain, session = error_scope(error_context)
            log_agent_error(
                domain=domain,
                session=session,
                tool=name,
                kind=getattr(tool_exc, "error_kind", "tool_failed"),
                message=str(tool_exc),
            )
        return f"Tool execution failed: {redact_secrets_in_text(str(tool_exc))}", "ok"


async def run_agent_loop(
    llm: Any,
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None,
    execute: ExecuteFn,
    max_rounds: int,
    max_tools_per_round: int = 8,
    temperature: float = 0.7,
    on_tool: OnToolFn | None = None,
    on_thinking: OnThinkFn | None = None,
    on_content: OnTextFn | None = None,
    on_round_start: Callable[[], Awaitable[None]] | None = None,
    drift_retry: bool = False,
    wrap_up_hint: dict[str, Any] | None = None,
    prepare_messages: Callable[[list[dict[str, Any]]], Awaitable[list[dict[str, Any]]]]
    | None = None,
    compact_observation: Callable[[str], Awaitable[str]] | None = None,
    error_context: dict[str, Any] | None = None,
    countdown_rounds: int = 0,
    round_retries: int = 0,
    final_round_tool_free: bool = False,
    budget_hint_enabled: bool = True,
    working_out: dict[str, Any] | None = None,
    allow_pause: bool = False,
) -> LoopResult:
    """Execute the tool loop until the model stops requesting tools or ``max_rounds`` is reached.

    As soon as the model returns body text without tool_calls, that body is the final answer (whether or not
    tools were used earlier)—the loop ends and the caller speaks it directly, without a second tool-free generation (matching terminal
    Agent closing semantics: the model stops acting = the turn ends).
    If, after tools were called, the model returns only tool_calls and reaches ``max_rounds``: ``final_content``
    is None, and the caller may generate a closing answer. Multiple tools in the same round execute in parallel (results are
    filled back in tool_calls order, preserving message pairing). Calls beyond ``max_tools_per_round`` stay
    declared in the assistant message and receive an explicit "not executed" observation, so protocol
    pairing holds and the model knows the budget cut them.

    ``on_thinking``: real-time callback for model reasoning—the LLM call in each round prefers
    streaming ``chat_message_stream`` (reasoning deltas are immediately visible, avoiding a silent connection during long reasoning);
    when the client lacks it or the protocol does not support it, fall back to non-streaming (reasoning is delivered once with the message);
    ``on_content``: optional real-time callback for raw body-text deltas (speculative streaming).
    Deltas only flow once the first tool round has completed: a pre-tool content round may
    still be drift-retried, so its text stays buffered and reaches the display through the
    caller's replay path instead. Callers must still treat every delta as provisional until
    the round completes; ``prepare_messages``: optional per-round context rewrite (LLM compression, memory inject).
    ``compact_observation``: optional per-tool-result rewrite; when omitted, observations are
    hard-capped with an explicit truncation marker.
    ``wrap_up_hint``: last-round system reminder; defaults to the shared wrap-up copy.
    ``error_context``: optional ``{"domain": ..., "session": ...}`` attached to
    persisted agent-error records (see ``platform.core.agent_error_log``).
    ``drift_retry``: when True, a pre-tool text-only round that merely
    narrates an action ("I will now search...") instead of working gets a
    one-shot correction hint and an immediate retry; only the first such
    round is corrected, and the last round is exempt (it must return text).
    ``countdown_rounds``: size of the soft-landing window before the round cap.
    Rounds that still have 1..countdown_rounds rounds after them (except the
    last, which gets ``wrap_up_hint``) receive a transient countdown nudge —
    advisory in the outer half ("conclude evidence gathering"), urgent in the
    inner half ("no new explorations, output the final answer").
    ``round_retries``: how many times a failed round LLM call is retried
    (bounded); 0 keeps the fail-fast behavior.
    ``final_round_tool_free``: when True, the last round's request omits the
    tools parameter entirely, so the model can only answer with text — a
    protocol-level guarantee of a final answer instead of an advisory hint the
    model can ignore. The caller's ``wrap_up_hint`` copy should match (no
    "call only one tool" phrasing).
    ``budget_hint_enabled``: when True (default), every round after the first
    carries a transient ``[Budget]`` system line (see :func:`budget_hint`)
    stating round/max-rounds/per-round width/calls spent. Never persisted.
    ``working_out``: optional dict receiving the loop's working copy under
    ``"working"``. The loop appends to its own ``list(messages)`` copy, so a
    caller that must persist mid-loop (cancel/timeout landing a paused round)
    reads the copy here instead of the loop-entry list it passed in.
    ``allow_pause``: opt-in for callers that implement the pause contract
    (an OPEN tool call plus :attr:`LoopResult.paused`, resumed out-of-band —
    the prep dialog flow). Off by default: a shared caller whose execute
    raises :class:`AgentPause` gets the pause text as a plain observation
    instead, keeping its history protocol-complete.

    Error contract: :class:`AgentHalt` ends the loop with its observation;
    :class:`AgentPause` ends the loop with the raised tool_call left OPEN (no
    tool result appended — the caller completes it out-of-band and resumes)
    when ``allow_pause`` is set; without it the pause text lands as a plain
    observation and the loop continues, keeping the history protocol-complete.
    :class:`ApiBusinessError` raised by ``execute`` propagates to the caller
    (business failures must not be disguised as model observations); when one
    call of a parallel batch raises it, the sibling results land first so the
    error does not cost the batch its finished observations. Any other tool
    exception becomes a ``"Tool execution failed: ..."`` observation.
    """
    if not tools or max_rounds <= 0:
        return LoopResult(messages=list(messages), final_content=None, tool_used=False)

    closing_hint = wrap_up_hint if wrap_up_hint is not None else _WRAP_UP_HINT
    working = list(messages)
    if working_out is not None:
        working_out["working"] = working
    tool_used = False
    halted = False
    paused = False
    thinking_parts: list[str] = []
    thinking_state = {"emitted": False}
    drift_corrected = False
    # Provider-reported usage of the LAST completed round (snapshot diff of the
    # client accumulator). Each round's prompt includes the full history, so the
    # final round's prompt is the real context occupancy; summing rounds would
    # inflate it N-fold.
    last_round_usage: dict[str, int] | None = None
    # Holding area for one-shot reminders (correction / closing): visible
    # only to the next LLM call, never persisted to working.
    transient: list[dict[str, Any]] = []
    # Total executed tool calls across rounds (budget-excluded declarations
    # never ran, so they don't count toward the model's spend either).
    tool_calls_so_far = 0
    # Environment anchor: exactly ONE model+date/time line per request as a
    # transient suffix — never persisted, so history carries no stale values.
    environment_hint = build_environment_hint(llm)
    # Output-cap continuation: one seamless resumption when a final answer was
    # cut by the model's max-output limit.
    continuation_used = False
    continuation_prefix = ""

    for round_i in range(max_rounds):
        if on_round_start is not None:
            # Round boundary: lets per-round stateful consumers (protocol
            # parsers, stream filters) reset before the next LLM call.
            await on_round_start()
        call_messages = list(working)
        is_last_round = round_i == max_rounds - 1
        if prepare_messages is not None:
            call_messages = await prepare_messages(call_messages)
        # Transient hints (one-call correction / closing prompt) are injected
        # after prepare_messages, for the same reason as the countdown nudge
        # below: domain rewrites (LLM compaction) hoist system-role messages
        # to the stable head, which would bury these one-call nudges far from
        # the generation point instead of at the strongest attention position.
        # The informational lines (environment anchor, budget) ride the same
        # transient-suffix slot first; the countdown / correction / closing
        # lines that follow carry actionable instructions and keep the
        # strongest (last) attention position.
        call_messages.append(environment_hint)
        if budget_hint_enabled and round_i > 0:
            call_messages.append(
                budget_hint(round_i, max_rounds, max_tools_per_round, tool_calls_so_far)
            )
        call_messages.extend(transient)
        transient = []
        # Inject the closing hint on the last round (visible only to this
        # call; never persisted to working).
        if is_last_round and round_i > 0:
            call_messages.append(closing_hint)
        # The countdown nudge is injected after prepare_messages: its text
        # changes every round, so placing it before the prepare hook would let
        # domain context rewrites move it into the stable head and punch
        # through the provider prefix cache. As a transient suffix it also
        # sits at the strongest attention position.
        if countdown_rounds > 0 and not is_last_round:
            remaining_rounds = max_rounds - round_i - 1
            if 0 < remaining_rounds <= countdown_rounds:
                urgent = remaining_rounds <= max(1, countdown_rounds // 2)
                call_messages.append(countdown_hint(remaining_rounds, urgent=urgent))

        round_thinking: list[str] = []
        emit_thinking = _make_thinking_emitter(round_thinking, thinking_state, on_thinking)

        # Tool-free final round: without a tools parameter the model can only
        # answer with text, so the cap produces a real answer instead of
        # another round of tool calls that ignores the advisory hint.
        round_tools = None if (final_round_tool_free and is_last_round) else tools

        msg: dict[str, Any] | None = None
        attempts_left = 1 + max(0, round_retries)
        retry_index = 0
        while attempts_left > 0:
            attempts_left -= 1
            try:
                before = _usage_totals(llm)
                # Speculative content streaming only after the first tool round:
                # a pre-tool content round may still be drift-retried, so its
                # text stays buffered and reaches display through the caller's
                # replay path. After tools have run, a content-only round is
                # always the final answer.
                emit_content = on_content if (on_content is not None and tool_used) else None
                msg = await _call_llm_round(
                    llm,
                    call_messages,
                    temperature=temperature,
                    tools=round_tools,
                    emit_thinking=emit_thinking,
                    emit_content=emit_content,
                )
                last_round_usage = _round_usage_delta(llm, before)
                break
            except Exception as e:
                if attempts_left == 0:
                    logger.warning(
                        "Agent round LLM failed round=%s: %s: %s",
                        round_i,
                        type(e).__name__,
                        e,
                    )
                    domain, session = error_scope(error_context)
                    log_agent_error(
                        domain=domain,
                        session=session,
                        kind="llm_round_failed",
                        message=f"round {round_i}: {e}",
                    )
                    break
                # Exponential backoff before retrying: an immediate re-call in
                # a rate-limit window just burns the remaining attempts.
                await asyncio.sleep(min(4.0, 0.5 * (2**retry_index)))
                retry_index += 1
                # A failed mid-stream attempt may have already emitted partial
                # reasoning deltas; drop them so the retry forms one clean
                # thinking segment instead of duplicating the head.
                round_thinking.clear()
                logger.warning(
                    "Agent round LLM call failed (%s: %s); retrying round=%s",
                    type(e).__name__,
                    e,
                    round_i,
                )
        if msg is None:
            break

        if not round_thinking:
            # Non-streaming path: reasoning arrives once with the message;
            # emit it here.
            reasoning = msg.get("reasoning")
            if isinstance(reasoning, str) and reasoning.strip():
                await emit_thinking(reasoning)
        if round_thinking:
            thinking_parts.append("".join(round_thinking))

        tool_calls = msg.get("tool_calls") or []
        finish_reason = str(msg.get("finish_reason") or "")
        truncated_output = finish_reason in ("length", "max_tokens") or finish_reason.startswith(
            "incomplete"
        )
        if not tool_calls:
            content = msg.get("content")
            text = str(content or "").strip()
            if truncated_output and text and not continuation_used and round_i < max_rounds - 1:
                # The answer hit the model's output cap mid-stream: keep the
                # partial answer in history and resume seamlessly next round
                # instead of shipping a silently amputated reply.
                continuation_used = True
                continuation_prefix += str(content or "")
                working.append(
                    {
                        "role": "assistant",
                        "content": content,
                    }
                )
                transient = [_CONTINUATION_HINT]
                logger.info(
                    "Agent final answer truncated (finish=%s, round=%s); continuing once",
                    finish_reason,
                    round_i,
                )
                continue
            if (
                drift_retry
                and not tool_used
                and text
                and len(text) < _DRIFT_MAX_CHARS
                and not drift_corrected
                and round_i < max_rounds - 1
            ):
                drift_corrected = True
                # The rejected narration never entered working, so quote it inside the
                # hint itself — the model cannot see a message that is not there.
                transient = [
                    {
                        "role": "system",
                        "content": (
                            _DRIFT_HINT["content"]
                            + f'\nFor reference, your unacted announcement was: "{text[:200]}"'
                        ),
                    }
                ]
                logger.info(
                    "Agent detects toolless action narration (round=%s, %s characters), injects correction prompts and tries again",
                    round_i,
                    len(text),
                )
                continue
            if content:
                final_text = continuation_prefix + str(content)
                if truncated_output:
                    # Continuation already spent: mark honestly instead of
                    # shipping a second silent amputation.
                    final_text += _TRUNCATION_MARKER
                return LoopResult(
                    messages=working,
                    final_content=final_text,
                    tool_used=tool_used,
                    thinking=_join_thinking(thinking_parts),
                    extras={"last_round_usage": last_round_usage} if last_round_usage else {},
                )
            break

        tool_used = True
        limited = tool_calls[:max_tools_per_round]
        dropped = tool_calls[max_tools_per_round:]
        # Declare every requested call so truncated ones stay protocol-paired;
        # their synthetic observations below tell the model what happened.
        assistant_turn: dict[str, Any] = {
            "role": "assistant",
            "content": msg.get("content"),
            "tool_calls": tool_calls,
        }
        # Anthropic tool loops require the prior turn's thinking blocks
        # (with signatures) to be echoed back verbatim.
        thinking_blocks = msg.get("thinking_blocks")
        if thinking_blocks:
            assistant_turn["thinking_blocks"] = thinking_blocks
        working.append(assistant_turn)

        allowed_names = declared_tool_names(round_tools)

        if truncated_output:
            # Tool arguments emitted under an output-token cap may be cut
            # mid-JSON. Never execute a partial call: annotate each request and
            # let the model re-issue it compactly on the next round.
            tool_used = True
            for position, tc in enumerate(tool_calls):
                fn = tc.get("function") or {}
                name = str(fn.get("name") or "")
                tc_id = str(tc.get("id") or f"call_{round_i}_{name}_{position}")
                observation = json.dumps(
                    {
                        "error": "truncated_tool_arguments",
                        "tool": name,
                        "message": (
                            "The model hit its output token limit while emitting this "
                            "tool call, so its arguments may be incomplete and the call "
                            "was not executed. Re-issue this call with valid arguments."
                        ),
                    },
                    ensure_ascii=False,
                )
                _land_tool_result(working, tc, observation, "ok", tc_id)
                await _notify_tool(on_tool, name, {}, observation, tc_id)
            continue

        coroutines = [
            _run_tool_call(
                tc,
                execute=execute,
                allowed_names=allowed_names,
                compact_observation=compact_observation,
                allow_pause=allow_pause,
                error_context=error_context,
            )
            for tc in limited
        ]
        outcomes = await asyncio.gather(*coroutines, return_exceptions=True)
        tool_calls_so_far += len(limited)
        halted = False
        paused = False
        # A business error must propagate to the caller, but not before the
        # sibling calls of the same round land their results: an early gather
        # exit would leave the batch's finished observations lost and the
        # working history with calls that can never be paired.
        business_error: ApiBusinessError | None = None
        # Position suffix keeps fallback ids collision-free even when the model
        # emitted several id-less calls of the same name in one round.
        for position, (tc, outcome) in enumerate(zip(limited, outcomes)):
            if isinstance(outcome, ApiBusinessError):
                if business_error is None:
                    business_error = outcome
                continue
            if isinstance(outcome, BaseException):  # pragma: no cover - defensive
                raise outcome
            result, status = outcome
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "")
            tc_id = str(tc.get("id") or f"call_{round_i}_{name}_{position}")
            _land_tool_result(working, tc, result, status, tc_id)
            await _notify_tool(
                on_tool, name, parse_tool_arguments(fn.get("arguments")), result, tc_id
            )
            halted = halted or status == "halt"
            paused = paused or status == "pause"
        if business_error is not None:
            raise business_error
        # Position suffix keeps synthetic ids collision-free even when the
        # model emitted several id-less calls of the same name this round.
        for position, tc in enumerate(dropped):
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "")
            tc_id = str(tc.get("id") or f"call_{round_i}_{name}_budget_{position}")
            if not tc.get("id"):
                tc["id"] = tc_id
            working.append(
                {
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": (
                        f"[{name}] Not executed: the per-round tool budget "
                        f"({max_tools_per_round}) was exhausted. Re-issue this call "
                        "next round if it is still needed."
                    ),
                }
            )
        if halted or paused:
            break

    return LoopResult(
        messages=working,
        final_content=None,
        tool_used=tool_used,
        halted=halted,
        paused=paused,
        thinking=_join_thinking(thinking_parts),
        extras={"last_round_usage": last_round_usage} if last_round_usage else {},
    )
