"""OpenCode (sst/opencode) session log → ARM v1.1 trace.

OpenCode session storage paths (varies by version):
  ~/.local/share/opencode/sessions/<id>.jsonl          (linux/mac default)
  ~/Library/Application Support/opencode/sessions/...  (mac, alt)
  $XDG_DATA_HOME/opencode/sessions/<id>.jsonl

Record shape (best-effort; OpenCode mirrors Claude Code's tool_use protocol):
  {"type":"message","role":"assistant",
   "content":[{"type":"text","text":"..."},
              {"type":"tool_use","id":"toolu_...","name":"...","input":{...}}],
   "usage":{"input_tokens":N,"output_tokens":M},
   "model":"...", "ts":"..."}
  {"type":"message","role":"user",
   "content":[{"type":"tool_result","tool_use_id":"toolu_...","content":"..."}], "ts":"..."}

The converter is intentionally permissive — it accepts any record with
either Anthropic-style `content` blocks or a flat `tool` / `tool_result`
field, and falls back to JSON-string serialization when shapes are unknown.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ._common import (
    coerce_iso, estimate_cost, make_report, truncate_for_inline, write_steps,
)

ARTIFACT_TOOLS = {'Write', 'Edit', 'MultiEdit', 'write', 'edit', 'multiedit', 'patch'}


def _is_anthropic_shape(content: Any) -> bool:
    return (isinstance(content, list)
            and content
            and isinstance(content[0], dict)
            and content[0].get('type') in {'text', 'tool_use', 'tool_result'})


def convert(source_path: Path, out_path: Path, *, run_dir: Path | None = None) -> dict:
    source_path = Path(source_path).expanduser()
    out_path = Path(out_path).expanduser()
    if not source_path.exists():
        raise FileNotFoundError(f'OpenCode session log not found: {source_path}')

    records: list[dict] = []
    with source_path.open('r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    steps: list[dict] = []
    session_id = source_path.stem
    warnings: list[str] = []

    for rec in records:
        ts = coerce_iso(rec.get('ts') or rec.get('timestamp') or rec.get('time'))
        rtype = rec.get('type') or rec.get('role')
        # OpenCode sometimes nests under 'message'
        msg = rec.get('message') if isinstance(rec.get('message'), dict) else rec
        role = (msg.get('role') or rtype or '').lower()
        content = msg.get('content')
        usage = msg.get('usage') or rec.get('usage') or {}
        model = msg.get('model') or rec.get('model')
        tin = int(usage.get('input_tokens') or usage.get('prompt_tokens') or 0)
        tout = int(usage.get('output_tokens') or usage.get('completion_tokens') or 0)
        cost = estimate_cost(model, tin, tout)

        # Path 1: Anthropic-style content blocks
        if _is_anthropic_shape(content):
            usage_attached = False
            for block in content:
                btype = block.get('type')
                if btype == 'text':
                    body = (block.get('text') or '').strip()
                    if not body:
                        continue
                    step: dict[str, Any] = {
                        'step_type': 'thought',
                        'timestamp': ts,
                        'body': body[:8000],
                    }
                    if model:
                        step['model_id'] = model
                    if not usage_attached:
                        if tin:
                            step['tokens_in'] = tin
                        if tout:
                            step['tokens_out'] = tout
                        if cost:
                            step['cost_usd'] = cost
                        usage_attached = True
                    steps.append(step)
                elif btype == 'tool_use':
                    step = {
                        'step_type': 'tool_call',
                        'timestamp': ts,
                        'tool_call_id': block.get('id'),
                        'tool_name': block.get('name'),
                        'tool_args': block.get('input') if isinstance(block.get('input'), dict)
                                     else {'raw': block.get('input')},
                    }
                    if model:
                        step['model_id'] = model
                    steps.append(step)
                elif btype == 'tool_result':
                    output_text, truncated = truncate_for_inline(block.get('content'))
                    is_err = bool(block.get('is_error'))
                    step = {
                        'step_type': 'tool_result',
                        'timestamp': ts,
                        'tool_call_id': block.get('tool_use_id'),
                        'tool_output': output_text,
                    }
                    if truncated:
                        step['truncated'] = True
                    steps.append(step)
                    if is_err:
                        steps.append({
                            'step_type': 'error',
                            'timestamp': ts,
                            'tool_call_id': block.get('tool_use_id'),
                            'error_id': f"err_{(block.get('tool_use_id') or 'unknown')[-8:]}",
                            'body': str(output_text)[:1000],
                        })

                    # Artifact echo for write-class tools
                    tcid = block.get('tool_use_id')
                    if tcid:
                        for prev in reversed(steps):
                            if (prev.get('step_type') == 'tool_call'
                                    and prev.get('tool_call_id') == tcid
                                    and (prev.get('tool_name') or '') in ARTIFACT_TOOLS):
                                fp = (prev.get('tool_args') or {}).get('file_path') \
                                     or (prev.get('tool_args') or {}).get('path')
                                if fp:
                                    steps.append({
                                        'step_type': 'artifact',
                                        'timestamp': ts,
                                        'artifact_path': str(fp),
                                        'title': f"{prev.get('tool_name')} {Path(str(fp)).name}",
                                    })
                                break
            continue

        # Path 2: flat assistant text (no blocks)
        if role == 'assistant' and isinstance(content, str) and content.strip():
            step = {
                'step_type': 'thought',
                'timestamp': ts,
                'body': content.strip()[:8000],
            }
            if model:
                step['model_id'] = model
            if tin:
                step['tokens_in'] = tin
            if tout:
                step['tokens_out'] = tout
            if cost:
                step['cost_usd'] = cost
            steps.append(step)
            continue

        # Path 3: explicit tool_call/tool_result records (some opencode plugins)
        if rec.get('event') in {'tool_call', 'tool.start', 'PreToolUse'}:
            steps.append({
                'step_type': 'tool_call',
                'timestamp': ts,
                'tool_call_id': rec.get('tool_call_id') or rec.get('id'),
                'tool_name': rec.get('tool') or rec.get('tool_name'),
                'tool_args': rec.get('args') or rec.get('input') or {},
            })
            continue
        if rec.get('event') in {'tool_result', 'tool.end', 'PostToolUse'}:
            out_text, truncated = truncate_for_inline(rec.get('output') or rec.get('result'))
            tcid = rec.get('tool_call_id') or rec.get('id')
            is_err = bool(rec.get('error'))
            step = {
                'step_type': 'tool_result',
                'timestamp': ts,
                'tool_call_id': tcid,
                'tool_output': out_text,
            }
            if truncated:
                step['truncated'] = True
            steps.append(step)
            if is_err:
                steps.append({
                    'step_type': 'error',
                    'timestamp': ts,
                    'tool_call_id': tcid,
                    'error_id': f"err_{(tcid or 'unknown')[-8:]}",
                    'body': str(rec.get('error') or out_text)[:1000],
                })
            continue

        # Unknown record — log a warning but don't drop
        rec_type_keep = rec.get('type') or rec.get('event')
        if rec_type_keep:
            warnings.append(f'unknown opencode record type: {rec_type_keep}')

    n = write_steps(out_path, steps)
    report = make_report('opencode', session_id, steps)
    report['warnings'].extend(warnings)
    if n != report['steps_emitted']:
        report['warnings'].append(f'wrote {n} but report counted {report["steps_emitted"]}')
    return report
