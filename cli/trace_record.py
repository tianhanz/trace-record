#!/usr/bin/env python3
"""trace-record — produce ARM v1.1 traces from agent CLI sessions.

Subcommands:

    trace-record convert --tool TOOL --in PATH [--out PATH]
        Convert a native session log into trace/trace.jsonl.
        TOOL: claude_code | opencode | cursor | openclaw | auto

    trace-record list-sessions [--tool TOOL] [--limit N]
        Show recent sessions on disk for each detected tool.

    trace-record validate PATH/trace.jsonl [--manifest PATH]
        Pre-flight check using the same rules the server applies.

    trace-record init
        Detect installed agent tools and wire the live recorder hook
        for each (Claude Code PostToolUse, OpenCode plugin, Cursor
        post-action, OpenClaw hook). Idempotent.

Exit codes:
    0 = success
    1 = user error (bad args, missing file)
    2 = validation failed (only for `validate`)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import platform
from pathlib import Path

# Allow running from source tree without install
HERE = Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from converters import CONVERTERS  # noqa: E402


# ── auto-detect: where are sessions on disk per tool ────────────────────

def _candidate_session_dirs() -> dict[str, list[Path]]:
    home = Path.home()
    sysname = platform.system()
    out: dict[str, list[Path]] = {
        'claude_code': [home / '.claude' / 'projects'],
        'opencode': [
            home / '.local' / 'share' / 'opencode' / 'sessions',
            Path(os.environ.get('XDG_DATA_HOME', '')) / 'opencode' / 'sessions'
                if os.environ.get('XDG_DATA_HOME') else None,
            home / 'Library' / 'Application Support' / 'opencode' / 'sessions',
        ],
        'cursor': [
            home / '.cursor' / 'projects',
            home / '.config' / 'Cursor' / 'User' / 'workspaceStorage',
            home / 'Library' / 'Application Support' / 'Cursor' / 'User' / 'workspaceStorage',
        ],
        'openclaw': [home / '.openclaw' / 'agents'],
    }
    # Filter to existing
    return {k: [p for p in v if p and p.exists()] for k, v in out.items()}


def _list_sessions(tool: str | None, limit: int) -> dict[str, list[Path]]:
    cands = _candidate_session_dirs()
    if tool:
        cands = {tool: cands.get(tool, [])}

    found: dict[str, list[Path]] = {}
    for t, dirs in cands.items():
        files: list[Path] = []
        for root in dirs:
            for ext in ('*.jsonl', '*.vscdb'):
                files.extend(root.rglob(ext))
        # Skip empty / hidden / lock files
        files = [f for f in files if f.is_file() and f.stat().st_size > 0
                 and not f.name.startswith('.')]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        found[t] = files[:limit]
    return found


def _detect_tool_from_path(p: Path) -> str:
    s = str(p)
    if '.claude/projects' in s:
        return 'claude_code'
    if '.openclaw/' in s:
        return 'openclaw'
    if '/Cursor/' in s or '/.cursor/' in s or s.endswith('.vscdb'):
        return 'cursor'
    if '/opencode/' in s:
        return 'opencode'
    # Last-ditch: peek at first record
    try:
        with p.open('r', encoding='utf-8', errors='ignore') as f:
            first = f.readline()
        rec = json.loads(first)
        if 'sessionId' in rec or 'parentUuid' in rec:
            return 'claude_code'
        if rec.get('event', '').startswith('agent.') or rec.get('event', '').startswith('tool.'):
            return 'openclaw'
    except (json.JSONDecodeError, OSError):
        pass
    return 'opencode'  # most permissive parser


# ── subcommand: convert ─────────────────────────────────────────────────

def cmd_convert(args) -> int:
    src = Path(args.input).expanduser()
    if not src.exists():
        print(f'error: input not found: {src}', file=sys.stderr)
        return 1

    tool = args.tool
    if tool == 'auto':
        tool = _detect_tool_from_path(src)
        print(f'detected tool: {tool}', file=sys.stderr)

    if tool not in CONVERTERS:
        print(f'error: unknown tool {tool!r}; expected one of {list(CONVERTERS)}',
              file=sys.stderr)
        return 1

    out = Path(args.output).expanduser() if args.output else Path('trace/trace.jsonl')
    converter = CONVERTERS[tool]
    report = converter(src, out)

    print(json.dumps(report, indent=2, ensure_ascii=False))
    print(f'\nwrote {report["steps_emitted"]} steps → {out}', file=sys.stderr)
    return 0


# ── subcommand: list-sessions ───────────────────────────────────────────

def cmd_list_sessions(args) -> int:
    found = _list_sessions(args.tool, args.limit)
    if not any(found.values()):
        print('no sessions found on disk for any supported tool')
        return 0
    for tool, files in found.items():
        if not files:
            continue
        print(f'\n[{tool}] {len(files)} recent session(s):')
        for f in files:
            mb = f.stat().st_size / 1024
            print(f'  {f}  ({mb:.1f} KiB)')
    return 0


# ── subcommand: validate ────────────────────────────────────────────────

def cmd_validate(args) -> int:
    """Pre-flight check using a stripped-down version of the server rules.

    For full anti-fraud (cost floor, stdout anchor, artifact existence),
    the server validate_trace runs on the zip — this CLI checks just the
    jsonl-internal rules so contestants can iterate locally.
    """
    src = Path(args.path).expanduser()
    if not src.exists():
        print(f'error: not found: {src}', file=sys.stderr)
        return 1

    steps: list[dict] = []
    bad_lines = 0
    with src.open('r', encoding='utf-8') as f:
        for i, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                steps.append(json.loads(line))
            except json.JSONDecodeError:
                bad_lines += 1

    valid_types = {'thought', 'tool_call', 'tool_result', 'artifact',
                   'decision', 'error', 'observation'}
    failures: list[str] = []
    warnings: list[str] = []

    if not steps:
        failures.append('no_steps: trace is empty')

    by_type: dict[str, int] = {}
    tool_calls: dict[str, dict] = {}
    tool_results: dict[str, dict] = {}
    errors_by_id: dict[str, int] = {}
    responds: set[str] = set()
    total_cost = 0.0
    total_tokens = 0

    for i, s in enumerate(steps):
        st = s.get('step_type')
        if st not in valid_types:
            failures.append(f'invalid_step_type at index {i}: {st!r}')
            continue
        by_type[st] = by_type.get(st, 0) + 1
        if st == 'tool_call':
            cid = s.get('tool_call_id')
            if not cid:
                failures.append(f'tool_call missing tool_call_id at index {i}')
            else:
                tool_calls[cid] = s
        elif st == 'tool_result':
            cid = s.get('tool_call_id')
            if not cid:
                failures.append(f'tool_result missing tool_call_id at index {i}')
            else:
                tool_results[cid] = s
        elif st == 'error':
            eid = s.get('error_id')
            if eid:
                errors_by_id[eid] = i
        if s.get('responds_to'):
            responds.add(s['responds_to'])
        try:
            total_cost += float(s.get('cost_usd') or 0)
        except (TypeError, ValueError):
            pass
        total_tokens += int(s.get('tokens_in') or 0) + int(s.get('tokens_out') or 0)

    # Pairing
    unpaired_calls = set(tool_calls) - set(tool_results)
    if unpaired_calls:
        failures.append(f'unpaired_tool_calls: {len(unpaired_calls)} (e.g. {list(unpaired_calls)[:3]})')

    # Hard gates (mirrors server thresholds)
    MIN_THOUGHTS = 3
    MIN_THOUGHT_CHARS = 80
    thoughts = [s for s in steps if s.get('step_type') == 'thought']
    rich_thoughts = [t for t in thoughts if len(t.get('body') or '') >= MIN_THOUGHT_CHARS]
    if len(rich_thoughts) < MIN_THOUGHTS:
        failures.append(
            f'thought_chain_thin: {len(rich_thoughts)} thoughts ≥{MIN_THOUGHT_CHARS} chars '
            f'(need {MIN_THOUGHTS})'
        )

    decisions = [s for s in steps if s.get('step_type') == 'decision']
    weak_decisions = [d for d in decisions if not (d.get('alternatives_considered') or [])]
    if decisions and weak_decisions:
        warnings.append(
            f'decision_no_alternatives: {len(weak_decisions)}/{len(decisions)} decisions lack alternatives_considered'
        )

    unresolved_errors = set(errors_by_id) - responds
    if unresolved_errors:
        warnings.append(f'errors_unresolved: {len(unresolved_errors)} (e.g. {list(unresolved_errors)[:3]})')

    if total_cost == 0 and total_tokens == 0:
        failures.append('zero_resource_signals: every step has cost=0 and tokens=0')

    if bad_lines:
        warnings.append(f'malformed_jsonl_lines: {bad_lines}')

    summary = {
        'path': str(src),
        'total_steps': len(steps),
        'by_type': by_type,
        'paired_tool_calls': f'{len(set(tool_calls) & set(tool_results))}/{len(tool_calls)}',
        'total_cost_usd': round(total_cost, 6),
        'total_tokens': total_tokens,
        'failures': failures,
        'warnings': warnings,
        'valid': len(failures) == 0,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if not failures else 2


# ── subcommand: init ────────────────────────────────────────────────────

CLAUDE_HOOK_CMD = '~/.local/bin/ears-trace'

def _patch_claude_settings() -> tuple[bool, str]:
    settings_path = Path.home() / '.claude' / 'settings.json'
    if not settings_path.parent.exists():
        return False, 'claude code not installed (~/.claude missing)'
    settings_path.parent.mkdir(exist_ok=True)
    if settings_path.exists():
        try:
            d = json.loads(settings_path.read_text())
        except json.JSONDecodeError:
            return False, 'malformed settings.json (refusing to overwrite)'
    else:
        d = {}
    hooks = d.setdefault('hooks', {})
    ptu = hooks.setdefault('PostToolUse', [])
    for h in ptu:
        for hh in h.get('hooks', []):
            if 'ears-trace' in hh.get('command', ''):
                return True, 'already configured'
    ptu.append({
        'matcher': 'Write|Edit|Bash',
        'hooks': [{'type': 'command', 'command': CLAUDE_HOOK_CMD}],
    })
    settings_path.write_text(json.dumps(d, indent=2))
    return True, 'PostToolUse hook installed'


def _opencode_plugin_path() -> Path:
    return Path.home() / '.config' / 'opencode' / 'plugins' / 'trace-record.ts'


OPENCODE_PLUGIN_TEMPLATE = '''// trace-record OpenCode plugin (auto-generated)
// On every tool result, append an ARM v1.1 step to ./trace/trace.jsonl
import { execSync } from 'node:child_process'

export default {
  name: 'trace-record',
  hooks: {
    'tool.start': async (ctx) => {
      execSync(`~/.local/bin/arm-emit --target trace/trace.jsonl --type tool_call ` +
               `--tool-name ${JSON.stringify(ctx.tool || '')} ` +
               `--tool-call-id ${JSON.stringify(ctx.id || '')} ` +
               `--tool-args-json ${JSON.stringify(JSON.stringify(ctx.args || {}))}`,
               { stdio: 'ignore' })
    },
    'tool.end': async (ctx) => {
      const t = ctx.error ? 'error' : 'tool_result'
      const eid = ctx.error ? ` --error-id err_${(ctx.id || 'x').slice(-8)}` : ''
      execSync(`~/.local/bin/arm-emit --target trace/trace.jsonl --type ${t}${eid} ` +
               `--tool-call-id ${JSON.stringify(ctx.id || '')} ` +
               `--tool-output ${JSON.stringify(String(ctx.output || ctx.result || '').slice(0, 4000))}`,
               { stdio: 'ignore' })
    },
  },
}
'''


def _patch_opencode() -> tuple[bool, str]:
    if not (Path.home() / '.config' / 'opencode').exists() and \
       not (Path.home() / '.local' / 'share' / 'opencode').exists():
        return False, 'opencode not installed'
    p = _opencode_plugin_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        return True, 'already configured'
    p.write_text(OPENCODE_PLUGIN_TEMPLATE)
    return True, f'plugin installed at {p}'


def _patch_cursor() -> tuple[bool, str]:
    # Cursor has no PostToolUse hook; install a git pre-commit hook that
    # converts the most recent agent transcript on every commit.
    cursor_dir = Path.home() / '.cursor'
    if not cursor_dir.exists():
        return False, 'cursor not detected (~/.cursor missing)'
    repo_git = Path.cwd() / '.git'
    if not repo_git.exists():
        return False, 'not in a git repo (cursor hook needs git pre-commit)'
    hook = repo_git / 'hooks' / 'pre-commit'
    snippet = '''
# trace-record: convert latest cursor transcript on commit
LATEST=$(ls -t ~/.cursor/projects/*/agent-transcripts/*.jsonl 2>/dev/null | head -1)
[ -n "$LATEST" ] && python3 -m trace_record convert --tool cursor --in "$LATEST" --out trace/trace.jsonl 2>/dev/null || true
'''
    if hook.exists() and 'trace-record' in hook.read_text():
        return True, 'already configured'
    hook.parent.mkdir(parents=True, exist_ok=True)
    if hook.exists():
        existing = hook.read_text().rstrip() + '\n'
    else:
        existing = '#!/bin/bash\n'
    hook.write_text(existing + snippet)
    hook.chmod(0o755)
    return True, f'git pre-commit hook updated: {hook}'


def _patch_openclaw() -> tuple[bool, str]:
    base = Path.home() / '.openclaw'
    if not base.exists():
        return False, 'openclaw not installed (~/.openclaw missing)'
    hooks_dir = base / 'hooks'
    hooks_dir.mkdir(exist_ok=True)
    h = hooks_dir / 'post-tool.sh'
    if h.exists() and 'arm-emit' in h.read_text():
        return True, 'already configured'
    h.write_text('''#!/bin/bash
# trace-record openclaw post-tool hook
# Invoked by openclaw with JSON event on stdin
python3 -c "
import json,sys,subprocess,pathlib
e = json.loads(sys.stdin.read() or '{}')
target = pathlib.Path('trace/trace.jsonl')
target.parent.mkdir(exist_ok=True, parents=True)
ev = (e.get('event') or '').lower()
if ev in {'tool.invoke','tool.start'}:
    args=['--type','tool_call','--tool-call-id',str(e.get('call_id','')),
          '--tool-name',str(e.get('tool','')),'--tool-args-json',json.dumps(e.get('args',{}))]
elif ev in {'tool.result','tool.end'}:
    is_err=bool(e.get('error') or e.get('failed'))
    args=['--type','error' if is_err else 'tool_result',
          '--tool-call-id',str(e.get('call_id','')),
          '--tool-output',str(e.get('output',''))[:4000]]
    if is_err: args += ['--error-id', f'err_{str(e.get(\"call_id\",\"x\"))[-8:]}']
else:
    sys.exit(0)
subprocess.run(['python3', str(pathlib.Path.home()/'.local/bin/arm-emit'),'--target',str(target)] + args, check=False)
"
''')
    h.chmod(0o755)
    return True, f'hook installed: {h}'


def cmd_init(args) -> int:
    targets = {
        'claude_code': _patch_claude_settings,
        'opencode': _patch_opencode,
        'cursor': _patch_cursor,
        'openclaw': _patch_openclaw,
    }
    if args.tool and args.tool != 'auto':
        targets = {args.tool: targets[args.tool]}
    print('trace-record init: detecting installed tools...\n')
    for name, fn in targets.items():
        ok, msg = fn()
        marker = '[OK]' if ok else '[--]'
        print(f'  {marker} {name:12s} {msg}')
    print('\nDone. Run an agent session, then `trace-record validate trace/trace.jsonl`.')
    return 0


# ── arg parsing ─────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog='trace-record',
                                description='Produce ARM v1.1 traces from agent CLI sessions.')
    sub = p.add_subparsers(dest='cmd', required=True)

    pc = sub.add_parser('convert', help='Convert a session log to ARM trace.jsonl')
    pc.add_argument('--tool', choices=['claude_code', 'opencode', 'cursor', 'openclaw', 'auto'],
                    default='auto')
    pc.add_argument('--in', dest='input', required=True)
    pc.add_argument('--out', dest='output', default='trace/trace.jsonl')
    pc.set_defaults(func=cmd_convert)

    pl = sub.add_parser('list-sessions', help='Find recent session logs on disk')
    pl.add_argument('--tool', choices=['claude_code', 'opencode', 'cursor', 'openclaw'],
                    default=None)
    pl.add_argument('--limit', type=int, default=5)
    pl.set_defaults(func=cmd_list_sessions)

    pv = sub.add_parser('validate', help='Pre-flight check on a trace.jsonl')
    pv.add_argument('path')
    pv.add_argument('--manifest', default=None, help='Optional arm_manifest.json for context')
    pv.set_defaults(func=cmd_validate)

    pi = sub.add_parser('init', help='Wire live recorder hooks for installed tools')
    pi.add_argument('--tool', choices=['claude_code', 'opencode', 'cursor', 'openclaw', 'auto'],
                    default='auto')
    pi.set_defaults(func=cmd_init)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    sys.exit(main())
