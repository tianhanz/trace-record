"""Cursor IDE chat/agent history → ARM v1.1 trace.

Two source paths supported:

  (A) Newer (preferred): per-project agent transcripts JSONL
      ~/.cursor/projects/<workspace-slug>/agent-transcripts/<session>.jsonl

  (B) Older / fallback: SQLite workspaceStorage state.vscdb
      Linux:   ~/.config/Cursor/User/workspaceStorage/<hash>/state.vscdb
      macOS:   ~/Library/Application Support/Cursor/User/workspaceStorage/<hash>/state.vscdb
      Windows: %APPDATA%\\Cursor\\User\\workspaceStorage\\<hash>\\state.vscdb
      Keys: composer.composerData (new), workbench.panel.aichat.view.aichat.chatdata (legacy)

Pass either a .jsonl path (A) or a .vscdb path (B). Auto-detect by extension.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from ._common import (
    coerce_iso, estimate_cost, make_report, truncate_for_inline, write_steps,
)


def _convert_jsonl(source_path: Path, out_path: Path) -> dict:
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
    return _records_to_steps(records, source_path.stem, out_path)


def _convert_sqlite(source_path: Path, out_path: Path) -> dict:
    conn = sqlite3.connect(f'file:{source_path}?mode=ro', uri=True)
    try:
        cur = conn.cursor()
        records: list[dict] = []
        seen_keys = []
        for key in (
            'composer.composerData',
            'workbench.panel.aichat.view.aichat.chatdata',
            'aiService.prompts',
            'aiService.generations',
        ):
            try:
                cur.execute('SELECT value FROM ItemTable WHERE key=?', (key,))
                row = cur.fetchone()
            except sqlite3.OperationalError:
                continue
            if not row or not row[0]:
                continue
            seen_keys.append(key)
            try:
                blob = json.loads(row[0])
            except (json.JSONDecodeError, TypeError):
                continue
            # composerData shape: {composers: [{name, conversation: [{type, text, ...}]}]}
            if isinstance(blob, dict) and 'composers' in blob:
                for comp in blob.get('composers') or []:
                    convo = comp.get('conversation') or []
                    for turn in convo:
                        if isinstance(turn, dict):
                            turn.setdefault('_composer', comp.get('name'))
                            records.append(turn)
            # legacy chatdata: {tabs: [{bubbles: [...]}]}
            elif isinstance(blob, dict) and 'tabs' in blob:
                for tab in blob.get('tabs') or []:
                    for b in (tab.get('bubbles') or []):
                        if isinstance(b, dict):
                            records.append(b)
            # prompts/generations: list of {text, timestamp}
            elif isinstance(blob, list):
                for item in blob:
                    if isinstance(item, dict):
                        item.setdefault('_source_key', key)
                        records.append(item)
    finally:
        conn.close()
    return _records_to_steps(records, source_path.stem, out_path)


def _records_to_steps(records: list[dict], session_id: str, out_path: Path) -> dict:
    steps: list[dict] = []
    warnings: list[str] = []

    for rec in records:
        ts = coerce_iso(
            rec.get('timestamp') or rec.get('createdAt') or rec.get('time')
            or rec.get('ts')
        )
        # Cursor uses several role/type names depending on version
        role = (rec.get('type') or rec.get('role')
                or rec.get('messageType') or '').lower()
        text = (rec.get('text') or rec.get('content') or rec.get('richText')
                or rec.get('response') or rec.get('prompt') or '')
        model = rec.get('modelType') or rec.get('model') or rec.get('modelName')

        # Cursor agent-transcripts new format may include tool_calls list
        tool_calls = rec.get('toolCalls') or rec.get('tools') or []

        if role in {'user', 'human', 'prompt', 1, '1'}:
            # User messages aren't usually trace-worthy as model thoughts,
            # but record as observation for context.
            if isinstance(text, str) and text.strip():
                steps.append({
                    'step_type': 'observation',
                    'timestamp': ts,
                    'title': 'user_input',
                    'body': text.strip()[:2000],
                })
            continue

        # Assistant text → thought
        if isinstance(text, str) and text.strip():
            step: dict[str, Any] = {
                'step_type': 'thought',
                'timestamp': ts,
                'body': text.strip()[:8000],
            }
            if model:
                step['model_id'] = str(model)
            usage = rec.get('usage') or {}
            tin = int(usage.get('input_tokens') or usage.get('promptTokens') or 0)
            tout = int(usage.get('output_tokens') or usage.get('completionTokens') or 0)
            if tin:
                step['tokens_in'] = tin
            if tout:
                step['tokens_out'] = tout
            if tin or tout:
                cost = estimate_cost(str(model) if model else None, tin, tout)
                if cost:
                    step['cost_usd'] = cost
            steps.append(step)

        # tool_calls → tool_call + tool_result steps
        for tc in tool_calls if isinstance(tool_calls, list) else []:
            if not isinstance(tc, dict):
                continue
            tcid = tc.get('id') or tc.get('toolCallId') or tc.get('callId')
            tname = tc.get('name') or tc.get('toolName') or tc.get('tool')
            targs = tc.get('input') or tc.get('args') or tc.get('arguments') or {}
            steps.append({
                'step_type': 'tool_call',
                'timestamp': ts,
                'tool_call_id': tcid,
                'tool_name': tname,
                'tool_args': targs if isinstance(targs, dict) else {'raw': targs},
            })
            output = tc.get('output') or tc.get('result') or tc.get('response')
            if output is not None:
                out_text, truncated = truncate_for_inline(output)
                is_err = bool(tc.get('error') or tc.get('isError'))
                rstep = {
                    'step_type': 'tool_result',
                    'timestamp': ts,
                    'tool_call_id': tcid,
                    'tool_output': out_text,
                }
                if truncated:
                    rstep['truncated'] = True
                steps.append(rstep)
                if is_err:
                    steps.append({
                        'step_type': 'error',
                        'timestamp': ts,
                        'tool_call_id': tcid,
                        'error_id': f"err_{(tcid or 'unknown')[-8:]}",
                        'body': str(tc.get('error') or out_text)[:1000],
                    })

                # Artifact for write-class tools (Cursor's edit_file, etc.)
                if tname and tname.lower() in {'edit_file', 'write_file', 'create_file', 'apply_patch'}:
                    fp = (targs or {}).get('target_file') or (targs or {}).get('path') \
                         or (targs or {}).get('file_path')
                    if fp:
                        steps.append({
                            'step_type': 'artifact',
                            'timestamp': ts,
                            'artifact_path': str(fp),
                            'title': f'{tname} {Path(str(fp)).name}',
                        })

    n = write_steps(out_path, steps)
    report = make_report('cursor', session_id, steps)
    report['warnings'].extend(warnings)
    if n != report['steps_emitted']:
        report['warnings'].append(f'wrote {n} but report counted {report["steps_emitted"]}')
    return report


def convert(source_path: Path, out_path: Path, *, run_dir: Path | None = None) -> dict:
    source_path = Path(source_path).expanduser()
    out_path = Path(out_path).expanduser()
    if not source_path.exists():
        raise FileNotFoundError(f'Cursor source not found: {source_path}')

    # Auto-detect by extension
    if source_path.suffix.lower() in {'.jsonl', '.json'}:
        return _convert_jsonl(source_path, out_path)
    if source_path.suffix.lower() in {'.vscdb', '.sqlite', '.db'}:
        return _convert_sqlite(source_path, out_path)
    # Heuristic: try sqlite first, fall back to jsonl
    try:
        return _convert_sqlite(source_path, out_path)
    except sqlite3.DatabaseError:
        return _convert_jsonl(source_path, out_path)
