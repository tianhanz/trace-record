"""Converters: native session log → ARM v1.1 trace/trace.jsonl

Each converter exposes:
    convert(source_path, out_path, *, run_dir=None) -> dict (ConversionReport)

ConversionReport keys:
    source_tool, session_id, steps_emitted, thoughts, tool_calls,
    tool_results, artifacts, decisions, errors, observations,
    first_ts, last_ts, wall_time_s, total_cost_usd,
    total_tokens_in, total_tokens_out, warnings
"""
from .claude_code import convert as convert_claude_code  # noqa: F401
from .opencode import convert as convert_opencode        # noqa: F401
from .cursor import convert as convert_cursor            # noqa: F401
from .openclaw import convert as convert_openclaw        # noqa: F401

CONVERTERS = {
    'claude_code': convert_claude_code,
    'opencode': convert_opencode,
    'cursor': convert_cursor,
    'openclaw': convert_openclaw,
}
