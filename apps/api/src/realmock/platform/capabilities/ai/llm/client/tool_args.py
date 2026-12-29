"""Parse LLM function-calling tool arguments (shared and independent of any business domain).

For OpenAI / Anthropic / custom OpenAI protocols, tool call arguments are usually JSON strings,
but may also be dict values (some SDKs parse them early). This function handles both consistently.
"""

from __future__ import annotations

import json
from typing import Any


def parse_tool_arguments(raw: str | dict[str, Any] | None) -> dict[str, Any]:
    """Parse tool arguments returned by the LLM (possibly a JSON string).

    Always returns a dict; returns {} when parsing fails, and the tool execution layer handles missing arguments.
    """
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def decode_tool_arguments(raw: str | dict[str, Any] | None) -> tuple[dict[str, Any], str | None]:
    """Decode function-calling arguments and report why a payload is unusable.

    Unlike :func:`parse_tool_arguments`, which silently falls back to ``{}``,
    this returns an actionable error for a non-empty payload that is not a JSON
    object. Agent loops surface that error to the model as the tool's
    observation instead of executing the tool with fabricated empty arguments.

    Returns:
        ``(arguments, error)``; ``error`` is ``None`` for a valid object (or an
        absent/blank payload, which legitimately means no arguments).
    """
    if raw is None:
        return {}, None
    if isinstance(raw, dict):
        return raw, None
    if not isinstance(raw, str):
        return {}, f"arguments must be a JSON object string, got {type(raw).__name__}"
    if not raw.strip():
        return {}, None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return (
            {},
            f"invalid JSON at character {exc.pos}: {exc.msg}. "
            "Re-issue the call with a valid JSON object of arguments.",
        )
    if not isinstance(data, dict):
        return (
            {},
            f"arguments must be a JSON object, got {type(data).__name__}. "
            "Re-issue the call with a JSON object of arguments.",
        )
    return data, None


__all__ = ["decode_tool_arguments", "parse_tool_arguments"]
