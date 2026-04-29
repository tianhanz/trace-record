# trace-record

Produce ARM v1.1 compliant `trace/trace.jsonl` from the native session logs of common agentic IDEs/CLIs, so submissions to **Playground for Agentic Science** pass the server-side trace anti-fraud checks.

Forked from [tianhanz/ears](https://github.com/tianhanz/ears) v7. Same state-machine PostToolUse hook for Claude Code, plus converters and live recorders for OpenCode, Cursor, and OpenClaw.

## Why this exists

The hackathon scorer rejects bundles whose `trace/trace.jsonl` fails any of:

| Check | Rule |
|---|---|
| `typed_step_type` | every row declares `step_type ∈ {thought, tool_call, tool_result, artifact, decision, error, observation}` |
| `tool_call_pairing` | every `tool_call` has a matching `tool_result` with the same `tool_call_id` |
| `timestamp_window` | step timestamps fall inside `execution.ran_at ± wall_time_s` |
| `artifact_existence` | every `step_type=artifact` row's `artifact_path` exists in the bundle |
| `cost_floor` | total `cost_usd` ≥ 0.01 |
| `stdout_anchor` | at least one step body is greppable in `execution/run.log` |

Hand-rolling a JSONL that satisfies all six is tedious. trace-record does it for you from the data your agent tool already records.

## Install

```bash
git clone <this-repo>
cd <this-repo>/tools/trace-record
bash install.sh
```

The installer:

1. Copies `ears-trace`, `ears-state`, `arm-emit`, and a `trace-record` wrapper into `~/.local/bin/`.
2. Copies 8 EARS skills into `~/.claude/skills/`.
3. Auto-detects which of {Claude Code, OpenCode, Cursor, OpenClaw} are installed and wires the right recorder via `trace-record init --tool auto`.

Idempotent — re-run any time.

## Supported tools

| Tool | Live mode | Post-hoc mode | Source path |
|---|---|---|---|
| **Claude Code** | PostToolUse hook → `arm-emit` | `convert --tool claude_code` | `~/.claude/projects/<hash>/<session>.jsonl` |
| **OpenCode** | TS plugin (`tool.start` / `tool.end`) | `convert --tool opencode` | `~/.local/share/opencode/sessions/*.jsonl` |
| **Cursor** | Git `pre-commit` runs converter | `convert --tool cursor` | `~/.cursor/projects/<slug>/agent-transcripts/*.jsonl` *or* `state.vscdb` |
| **OpenClaw** | `~/.openclaw/hooks/post-tool.sh` | `convert --tool openclaw` | `~/.openclaw/agents/<id>/sessions/*.jsonl` |

## Quickstart per tool

### Claude Code

```bash
# Already wired by install.sh — just work normally.
# Trace lands at ./trace/trace.jsonl in whatever repo you're working in.
trace-record validate trace/trace.jsonl
```

### OpenCode

```bash
# install.sh writes ~/.config/opencode/plugins/trace-record.ts.
# Restart opencode once. Then work normally; trace.jsonl is updated live.
trace-record validate trace/trace.jsonl
```

### Cursor

```bash
# install.sh adds a pre-commit hook that converts the latest agent-transcripts
# JSONL on every commit. To convert manually right now:
trace-record list-sessions --tool cursor
trace-record convert --tool cursor --in <path-from-list> --out trace/trace.jsonl
```

If your Cursor version uses the SQLite chat store (older builds), point `--in` at:

```
~/.config/Cursor/User/workspaceStorage/<hash>/state.vscdb     # Linux
~/Library/Application Support/Cursor/User/workspaceStorage/<hash>/state.vscdb   # macOS
```

### OpenClaw

```bash
# install.sh writes ~/.openclaw/hooks/post-tool.sh that calls arm-emit
# after every tool invocation. Or convert post-hoc:
trace-record list-sessions --tool openclaw
trace-record convert --tool openclaw --in <session.jsonl> --out trace/trace.jsonl
```

## CLI reference

```bash
trace-record list-sessions [--tool {auto,claude_code,opencode,cursor,openclaw}] [--limit N]
trace-record convert      --tool {auto,...} --in <session-log> [--out trace/trace.jsonl]
trace-record validate      <trace.jsonl>
trace-record init          [--tool {auto,...}]
```

`validate` mirrors the server. Exit codes:

- `0` — valid (may include warnings)
- `2` — failed at least one server-blocking rule

## What the recorder emits

Every captured event becomes one ARM step. Examples:

```json
{"step_type":"thought","timestamp":"2026-04-29T10:00:00Z","model_id":"claude-opus-4-7","tokens_in":1234,"tokens_out":678,"cost_usd":0.01388,"body":"I'll start by reading the paper..."}
{"step_type":"tool_call","timestamp":"2026-04-29T10:00:01Z","tool_call_id":"toolu_abc","tool_name":"Read","tool_args":{"file_path":"paper/paper.pdf"}}
{"step_type":"tool_result","timestamp":"2026-04-29T10:00:02Z","tool_call_id":"toolu_abc","tool_output":"<content>","truncated":false}
{"step_type":"artifact","timestamp":"2026-04-29T10:00:30Z","artifact_path":"src/reproduce.py","title":"Write reproduce.py"}
{"step_type":"error","timestamp":"2026-04-29T10:01:00Z","error_id":"err_a1b2c3d4","tool_call_id":"toolu_def","body":"FileNotFoundError: data.csv"}
{"step_type":"decision","timestamp":"2026-04-29T10:01:30Z","responds_to":"err_a1b2c3d4","title":"download data first","alternatives_considered":[{"option":"hardcode path","reason":"too brittle"}]}
```

Information density covers the six anti-fraud rules **and** is rich enough for downstream `/distill` knowledge extraction.

## Layout

```
tools/trace-record/
├── install.sh
├── hooks/
│   ├── ears-trace          # PostToolUse hook (forked from EARS)
│   ├── ears-state          # state helper
│   └── arm-emit            # Python sidecar: append one ARM v1.1 step
├── cli/trace_record.py     # convert / list-sessions / validate / init
├── converters/
│   ├── _common.py          # cost table, ISO coercion, JSONL writer
│   ├── claude_code.py
│   ├── opencode.py
│   ├── cursor.py           # JSONL + SQLite paths
│   └── openclaw.py
├── skills/                 # 8 Claude Code skills
└── protocol/CLAUDE.md.append
```

## Smoke test

```bash
# Convert a synthetic Claude Code session
python3 cli/trace_record.py list-sessions --tool claude_code --limit 1
python3 cli/trace_record.py convert --tool claude_code --in <one-session.jsonl> --out /tmp/t.jsonl
python3 cli/trace_record.py validate /tmp/t.jsonl
```

## License

MIT (same as EARS upstream).
