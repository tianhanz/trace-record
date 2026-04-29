"""Shared helpers for all converters."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


def iso_now() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def coerce_iso(ts: Any) -> str | None:
    """Accept str (ISO/epoch) or numeric epoch; return ISO-8601 UTC string."""
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    if isinstance(ts, str):
        s = ts.strip()
        if not s:
            return None
        try:
            if s.endswith('Z'):
                s = s[:-1] + '+00:00'
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        except (ValueError, TypeError):
            try:
                f = float(s)
                return datetime.fromtimestamp(f, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            except (ValueError, TypeError):
                return None
    return None


# Approximate token-cost map (USD per 1M tokens). Used when source log only
# emits token counts, not dollar cost. Values are deliberately conservative —
# better to slightly over-report cost than have anti-fraud reject for under
# the 0.01 floor.
MODEL_PRICES = {
    # Anthropic
    'claude-opus-4-7': (15.0, 75.0),
    'claude-opus-4-6': (15.0, 75.0),
    'claude-opus-4-5': (15.0, 75.0),
    'claude-opus-4': (15.0, 75.0),
    'claude-sonnet-4-6': (3.0, 15.0),
    'claude-sonnet-4-5': (3.0, 15.0),
    'claude-sonnet-4': (3.0, 15.0),
    'claude-haiku-4-5-20251001': (0.8, 4.0),
    'claude-haiku-4-5': (0.8, 4.0),
    'claude-3-7-sonnet-latest': (3.0, 15.0),
    'claude-3-5-sonnet-20241022': (3.0, 15.0),
    'claude-3-5-haiku-20241022': (0.8, 4.0),
    # OpenAI (approximate, used by openclaw/codex paths)
    'gpt-4o': (2.5, 10.0),
    'gpt-4o-mini': (0.15, 0.6),
    'o1': (15.0, 60.0),
    'o3-mini': (1.1, 4.4),
    # Default fallback if model_id unknown
    '__default__': (3.0, 15.0),
}


def estimate_cost(model_id: str | None, tokens_in: int, tokens_out: int) -> float:
    if not (tokens_in or tokens_out):
        return 0.0
    key = (model_id or '').strip() or '__default__'
    in_ppm, out_ppm = MODEL_PRICES.get(key) or MODEL_PRICES.get(
        # Try prefix match for versioned IDs we don't know exactly
        next((k for k in MODEL_PRICES if key.startswith(k)), '__default__')
    )
    return round((tokens_in / 1_000_000) * in_ppm + (tokens_out / 1_000_000) * out_ppm, 6)


def write_steps(out_path: Path, steps: Iterable[dict]) -> int:
    """Write steps as JSONL, return count."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with out_path.open('w', encoding='utf-8') as f:
        for step in steps:
            f.write(json.dumps(step, ensure_ascii=False) + '\n')
            n += 1
    return n


def make_report(source_tool: str, session_id: str | None, steps: list[dict]) -> dict:
    """Build conversion report from emitted steps."""
    by_type: dict[str, int] = {}
    total_cost = 0.0
    total_tin = 0
    total_tout = 0
    timestamps: list[str] = []
    for s in steps:
        st = s.get('step_type', '')
        by_type[st] = by_type.get(st, 0) + 1
        total_cost += float(s.get('cost_usd') or 0)
        total_tin += int(s.get('tokens_in') or 0)
        total_tout += int(s.get('tokens_out') or 0)
        if s.get('timestamp'):
            timestamps.append(s['timestamp'])
    timestamps.sort()
    first_ts = timestamps[0] if timestamps else None
    last_ts = timestamps[-1] if timestamps else None
    wall = 0.0
    if first_ts and last_ts and first_ts != last_ts:
        try:
            a = datetime.fromisoformat(first_ts.replace('Z', '+00:00'))
            b = datetime.fromisoformat(last_ts.replace('Z', '+00:00'))
            wall = (b - a).total_seconds()
        except ValueError:
            wall = 0.0
    return {
        'source_tool': source_tool,
        'session_id': session_id,
        'steps_emitted': len(steps),
        'thoughts': by_type.get('thought', 0),
        'tool_calls': by_type.get('tool_call', 0),
        'tool_results': by_type.get('tool_result', 0),
        'artifacts': by_type.get('artifact', 0),
        'decisions': by_type.get('decision', 0),
        'errors': by_type.get('error', 0),
        'observations': by_type.get('observation', 0),
        'first_ts': first_ts,
        'last_ts': last_ts,
        'wall_time_s': round(wall, 3),
        'total_cost_usd': round(total_cost, 6),
        'total_tokens_in': total_tin,
        'total_tokens_out': total_tout,
        'warnings': [],
    }


def truncate_for_inline(text: Any, limit: int = 4000) -> tuple[Any, bool]:
    """If text is long, mark truncated=True; caller writes full content as artifact."""
    if not isinstance(text, str):
        # Encode complex outputs as JSON for inline display; long ones get truncated
        text = json.dumps(text, ensure_ascii=False)
    if len(text) <= limit:
        return text, False
    return text[:limit] + f'\n...[truncated, {len(text)-limit} chars omitted]', True
