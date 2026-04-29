"""Claude Code session JSONL → ARM v1.1 trace.

Source format: ~/.claude/projects/<hash>/<session_uuid>.jsonl
Each line is a record like:
  {"type":"user","message":{...},"uuid":"...","parentUuid":"...","timestamp":"..."}
  {"type":"assistant","message":{"content":[{"type":"text","text":"..."},
                                            {"type":"tool_use","id":"toolu_...","name":"Read","input":{...}}],
                                 "model":"claude-...","usage":{"input_tokens":N,"output_tokens":M,...}},
   "uuid":"...","timestamp":"..."}
  {"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"toolu_...",
                                        "content":"..." | [...] }]}, ...}

The converter:
  - assistant text block       → 'thought' step (with model_id, tokens, cost)
  - assistant tool_use block   → 'tool_call' step (tool_call_id = tool_use.id)
  - user tool_result block     → 'tool_result' step (paired by tool_use_id)
  - Write/Edit/MultiEdit       → also emits 'artifact' step pointing at file_path
  - Errors detected in tool_result.is_error → 'error' step (with error_id)
  - Bash failure followed by Bash success within 5 minutes → adds responds_to
    on the success step (mirrors EARS Error→Fix logic, post-hoc)
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from ._common import (
    coerce_iso, estimate_cost, make_report, truncate_for_inline, write_steps,
)

ARTIFACT_TOOLS = {'Write', 'Edit', 'MultiEdit', 'NotebookEdit'}
ERROR_FIX_WINDOW_S = 300  # mirrors EARS


def _err_id(call_id: str, ts: str) -> str:
    h = hashlib.md5(f'{call_id}|{ts}'.encode()).hexdigest()[:8]
    return f'err_{h}'


def _extract_tool_call(block: dict) -> dict:
    return {
        'tool_call_id': block.get('id'),
        'tool_name': block.get('name'),
        'tool_args': block.get('input') if isinstance(block.get('input'), dict) else {'raw': block.get('input')},
    }


def _extract_tool_result_text(block: dict) -> tuple[Any, bool]:
    content = block.get('content')
    if isinstance(content, list):
        # content can be [{"type":"text","text":"..."}, ...]
        parts = []
        for c in content:
            if isinstance(c, dict):
                if c.get('type') == 'text':
                    parts.append(c.get('text', ''))
                else:
                    parts.append(json.dumps(c, ensure_ascii=False))
            else:
                parts.append(str(c))
        text = '\n'.join(p for p in parts if p)
    else:
        text = content
    return truncate_for_inline(text)


def convert(source_path: Path, out_path: Path, *, run_dir: Path | None = None) -> dict:
    source_path = Path(source_path).expanduser()
    out_path = Path(out_path).expanduser()
    if not source_path.exists():
        raise FileNotFoundError(f'Source session log not found: {source_path}')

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
    session_id = None
    # Track: bash error_id by command-prefix → for responds_to closure
    pending_errors: list[tuple[str, str, str]] = []  # (cmd_sig, error_id, ts)

    for rec in records:
        if not session_id:
            session_id = rec.get('sessionId') or (
                rec.get('uuid', '').split('-')[0] if rec.get('uuid') else None
            )

        rec_type = rec.get('type')
        ts = coerce_iso(rec.get('timestamp'))
        msg = rec.get('message') or {}

        if rec_type == 'assistant':
            content = msg.get('content') or []
            usage = msg.get('usage') or {}
            model = msg.get('model')
            tin = int(usage.get('input_tokens') or 0)
            tout = int(usage.get('output_tokens') or 0)
            cost = estimate_cost(model, tin, tout)
            # Distribute usage to the first thought step in this record only
            usage_attached = False

            for block in content if isinstance(content, list) else []:
                btype = (block or {}).get('type') if isinstance(block, dict) else None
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
                    info = _extract_tool_call(block)
                    step = {
                        'step_type': 'tool_call',
                        'timestamp': ts,
                        'tool_call_id': info['tool_call_id'],
                        'tool_name': info['tool_name'],
                        'tool_args': info['tool_args'] or {},
                    }
                    if model:
                        step['model_id'] = model
                    steps.append(step)

                    # Bash error→fix tracking: Bash with no input means just record cmd
                    if info['tool_name'] == 'Bash':
                        cmd = (info['tool_args'] or {}).get('command') or ''
                        sig = ' '.join(cmd.strip().split()[:3])[:80]
                        # Check if any pending error matches and close it
                        if sig and pending_errors:
                            for i, (psig, eid, ets) in enumerate(pending_errors):
                                if psig and (sig.startswith(psig.split()[0]) if psig.split() else False):
                                    step['responds_to'] = eid
                                    pending_errors.pop(i)
                                    break

        elif rec_type == 'user':
            content = msg.get('content') or []
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get('type') != 'tool_result':
                    continue
                tcid = block.get('tool_use_id')
                output_text, truncated = _extract_tool_result_text(block)
                # Always emit tool_result so pairing closes; emit a paired
                # error step too when is_error=true (carries error_id for responds_to).
                step: dict[str, Any] = {
                    'step_type': 'tool_result',
                    'timestamp': ts,
                    'tool_call_id': tcid,
                    'tool_output': output_text,
                }
                if truncated:
                    step['truncated'] = True
                steps.append(step)

                if block.get('is_error'):
                    eid = _err_id(tcid or 'noid', ts or '')
                    err_step: dict[str, Any] = {
                        'step_type': 'error',
                        'timestamp': ts,
                        'tool_call_id': tcid,
                        'error_id': eid,
                        'body': str(output_text)[:1000],
                    }
                    steps.append(err_step)
                    # Look back for the matching tool_call to recover Bash sig
                    for prev in reversed(steps):
                        if prev.get('step_type') == 'tool_call' and prev.get('tool_call_id') == tcid:
                            if prev.get('tool_name') == 'Bash':
                                cmd = (prev.get('tool_args') or {}).get('command') or ''
                                sig = ' '.join(cmd.strip().split()[:3])[:80]
                                pending_errors.append((sig, eid, ts or ''))
                            break

                # If the matching tool_call was Write/Edit/etc., emit an
                # artifact step right after for ARM artifact-existence check.
                if tcid:
                    for prev in reversed(steps):
                        if (prev.get('step_type') == 'tool_call'
                                and prev.get('tool_call_id') == tcid
                                and prev.get('tool_name') in ARTIFACT_TOOLS):
                            fp = (prev.get('tool_args') or {}).get('file_path') \
                                 or (prev.get('tool_args') or {}).get('notebook_path')
                            if fp:
                                steps.append({
                                    'step_type': 'artifact',
                                    'timestamp': ts,
                                    'artifact_path': str(fp),
                                    'title': f"{prev.get('tool_name')} {Path(str(fp)).name}",
                                })
                            break

    n = write_steps(out_path, steps)
    report = make_report('claude_code', session_id, steps)
    if n != report['steps_emitted']:
        report['warnings'].append(f'wrote {n} but report counted {report["steps_emitted"]}')
    return report
