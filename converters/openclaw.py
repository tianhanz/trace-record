"""OpenClaw session JSONL → ARM v1.1 trace.

Source: ~/.openclaw/agents/<agentId>/sessions/<session_id>.jsonl

Per public docs (markaicode.com audit guide + clawhub skill repo), each line
is a structured event record. Format varies by version but the common shapes
observed in the wild are:

  Event-style (preferred, post-1.x):
    {"event":"agent.message","role":"assistant","content":"...",
     "model":"...","usage":{...},"ts":"..."}
    {"event":"tool.invoke","tool":"shell","args":{...},
     "call_id":"...","ts":"..."}
    {"event":"tool.result","call_id":"...","output":"...","error":false,"ts":"..."}
    {"event":"agent.error","call_id":"...","message":"...","ts":"..."}

  Conversation-style (legacy):
    {"turn":N,"role":"assistant"|"user","content":[...],"timestamp":"..."}

The converter handles both — when in doubt, it falls back to the OpenCode
shape since OpenClaw's `agent.message` records mirror Anthropic content blocks.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ._common import (
    coerce_iso, estimate_cost, make_report, truncate_for_inline, write_steps,
)
from .opencode import convert as opencode_convert  # for fallback

ARTIFACT_TOOLS = {'write_file', 'edit_file', 'apply_patch', 'create_file',
                  'shell', 'Bash'}  # shell only emits artifact if cwd file changed


def convert(source_path: Path, out_path: Path, *, run_dir: Path | None = None) -> dict:
    source_path = Path(source_path).expanduser()
    out_path = Path(out_path).expanduser()
    if not source_path.exists():
        raise FileNotFoundError(f'OpenClaw session log not found: {source_path}')

    # Peek at first non-empty line to decide format
    first_rec = None
    with source_path.open('r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                first_rec = json.loads(line)
                break
            except json.JSONDecodeError:
                continue

    if first_rec is None:
        write_steps(out_path, [])
        return make_report('openclaw', source_path.stem, [])

    # If it looks like Anthropic content blocks or has 'message' wrapper,
    # delegate to opencode converter (which is permissive).
    if isinstance(first_rec, dict) and (
        first_rec.get('type') == 'message'
        or (first_rec.get('content') and isinstance(first_rec.get('content'), list))
    ):
        report = opencode_convert(source_path, out_path)
        report['source_tool'] = 'openclaw'
        return report

    # Event-style parser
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
    warnings: list[str] = []
    session_id = source_path.stem

    for rec in records:
        ts = coerce_iso(rec.get('ts') or rec.get('timestamp') or rec.get('time'))
        event = (rec.get('event') or rec.get('type') or '').lower()
        role = (rec.get('role') or '').lower()

        # agent.message: assistant turn
        if event in {'agent.message', 'assistant.message'} or role == 'assistant':
            text = rec.get('content') or rec.get('text') or rec.get('message') or ''
            if isinstance(text, list):
                # Some versions emit content blocks; handle text blocks only here
                parts = [b.get('text', '') for b in text if isinstance(b, dict) and b.get('type') == 'text']
                text = '\n'.join(p for p in parts if p)
            if isinstance(text, str) and text.strip():
                model = rec.get('model') or rec.get('agent_model')
                usage = rec.get('usage') or {}
                tin = int(usage.get('input_tokens') or usage.get('prompt_tokens') or 0)
                tout = int(usage.get('output_tokens') or usage.get('completion_tokens') or 0)
                step: dict[str, Any] = {
                    'step_type': 'thought',
                    'timestamp': ts,
                    'body': text.strip()[:8000],
                }
                if model:
                    step['model_id'] = str(model)
                if tin:
                    step['tokens_in'] = tin
                if tout:
                    step['tokens_out'] = tout
                if tin or tout:
                    cost = estimate_cost(str(model) if model else None, tin, tout)
                    if cost:
                        step['cost_usd'] = cost
                steps.append(step)
            continue

        # tool.invoke: tool call
        if event in {'tool.invoke', 'tool.call', 'tool.start', 'pretooluse'}:
            steps.append({
                'step_type': 'tool_call',
                'timestamp': ts,
                'tool_call_id': rec.get('call_id') or rec.get('tool_call_id') or rec.get('id'),
                'tool_name': rec.get('tool') or rec.get('name') or rec.get('tool_name'),
                'tool_args': rec.get('args') or rec.get('input') or rec.get('arguments') or {},
            })
            continue

        # tool.result: tool result + optional error
        if event in {'tool.result', 'tool.end', 'tool.complete', 'posttooluse'}:
            tcid = rec.get('call_id') or rec.get('tool_call_id') or rec.get('id')
            output = rec.get('output') or rec.get('result') or rec.get('response')
            out_text, truncated = truncate_for_inline(output)
            is_err = bool(rec.get('error') or rec.get('is_error') or rec.get('failed'))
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
                    'body': (rec.get('error') if isinstance(rec.get('error'), str)
                             else rec.get('message') or str(out_text)[:1000]),
                })

            # Artifact echo for write-class tools
            if tcid:
                for prev in reversed(steps):
                    if (prev.get('step_type') == 'tool_call'
                            and prev.get('tool_call_id') == tcid
                            and (prev.get('tool_name') or '') in ARTIFACT_TOOLS):
                        targs = prev.get('tool_args') or {}
                        fp = targs.get('path') or targs.get('file_path') \
                             or targs.get('target_file')
                        if fp:
                            steps.append({
                                'step_type': 'artifact',
                                'timestamp': ts,
                                'artifact_path': str(fp),
                                'title': f"{prev.get('tool_name')} {Path(str(fp)).name}",
                            })
                        break
            continue

        # agent.error / decision / observation passthroughs
        if event in {'agent.error', 'error'}:
            tcid = rec.get('call_id') or rec.get('tool_call_id')
            steps.append({
                'step_type': 'error',
                'timestamp': ts,
                'error_id': f"err_{(tcid or session_id)[-8:]}",
                'body': str(rec.get('message') or rec.get('error') or rec)[:2000],
            })
            continue
        if event == 'agent.decision':
            steps.append({
                'step_type': 'decision',
                'timestamp': ts,
                'title': rec.get('title') or 'decision',
                'body': str(rec.get('content') or rec.get('rationale') or '')[:2000],
                'alternatives_considered': rec.get('alternatives') or [],
            })
            continue
        if event in {'agent.observation', 'observation'}:
            steps.append({
                'step_type': 'observation',
                'timestamp': ts,
                'body': str(rec.get('content') or rec.get('text') or '')[:2000],
            })
            continue

        if event:
            warnings.append(f'unknown openclaw event: {event}')

    n = write_steps(out_path, steps)
    report = make_report('openclaw', session_id, steps)
    report['warnings'].extend(warnings)
    if n != report['steps_emitted']:
        report['warnings'].append(f'wrote {n} but report counted {report["steps_emitted"]}')
    return report
